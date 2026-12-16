"""When the widget may ask Garmin (D11): one successful fetch a day, and few calls until then.

`Schedule` answers one question for each of the two things the widget asks for, the day's brief
and the workout list: in how many seconds is it due (0: now, infinity: not today any more)?
Requests, the timer and the refresh itself all go by these answers.

- Brief: never again once the stored report is full. Before the night's sleep is there, a refresh
  only probes for it (`PROBE_PAUSES`). A report with the sleep but without something else is
  asked for again at most `len(RETRY_PAUSES)` times.
- Workout list: once after the day's report is stored, and once from `EVENING_LIST` on, unless
  today's workout is known by then.
- Garmin failed: `FAILURE_PAUSES`, for the brief and the list separately. A rejected login or a
  rate limit stops both for `BACKOFF_SECONDS`.
- At most `DAILY_CALLS` calls a day, with room kept for the evening list.

What is done is read from the stored record, so a restart does not repeat it. Pauses, counters
and the cap live in memory: a restart or a new day resets them. Not thread-safe: the widget calls
it under its lock. `now` is always a wall-clock timestamp; hours are the server's local time.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, NamedTuple

from garmin_mcp import auth
from garmin_mcp.reports import Record

MINUTE, HOUR = 60, 60 * 60

# Garmin is asked from 07:00, before 23:00.
DAY_START, DAY_END = time(7), time(23)
# The second workout list of the day, so that today's workout shows the same evening.
EVENING_LIST = time(22, 30)

# The pause after the 1st, 2nd, ... time in a row; the last one repeats.
FAILURE_PAUSES = (30 * MINUTE, HOUR, 3 * HOUR)
# The pause after the day's 1st, 2nd, ... probe that found no sleep.
PROBE_PAUSES = (30 * MINUTE,) * 6 + (HOUR, 3 * HOUR)
# From this probe on the brief is fetched even without sleep, until that succeeds once: a night
# without the watch may still have a readiness score.
FORCED_BRIEF_PROBE = 6
# The pause before the 1st and the 2nd retry of a report that lacks something.
RETRY_PAUSES = (30 * MINUTE, HOUR)
BACKOFF_SECONDS = HOUR

DAILY_CALLS = 30
PROBE_CALLS, BRIEF_CALLS, LIST_CALLS = 1, 5, 1

LOGIN_REQUIRED = "login_required"
RATE_LIMITED = "rate_limited"
UNAVAILABLE = "unavailable"


def _step(pauses: Sequence[float], count: int) -> float:
    return pauses[min(count, len(pauses)) - 1]


def _left(since: float, seconds: float, now: float) -> float:
    """What is left of a pause; nothing when the clock was set back to before it."""
    passed = now - since
    return seconds - passed if 0 <= passed < seconds else 0


def is_complete(report: dict[str, Any]) -> bool:
    """Readiness score, sleep and HRV are all there."""
    return None not in (
        report["readiness"]["score"],
        report["sleep"]["total_min"],
        report["hrv"]["last_night"],
    )


def is_full(report: dict[str, Any]) -> bool:
    """Complete and with the body battery: nothing is left to ask for today."""
    return is_complete(report) and report["body_battery"] is not None


def has_sleep(report: dict[str, Any]) -> bool:
    return report["sleep"]["total_min"] is not None


def is_day(now: float) -> bool:
    return DAY_START <= datetime.fromtimestamp(now).time() < DAY_END


def until_daytime(now: float, delay: float) -> float:
    """`delay`, extended to the next 07:00 when it would end at night; infinity: tomorrow's."""
    if math.isinf(delay):
        morning = datetime.fromtimestamp(now).date() + timedelta(days=1)
    elif is_day(now + delay):
        return delay
    else:
        wake = datetime.fromtimestamp(now + delay)
        morning = wake.date() if wake.time() < DAY_START else wake.date() + timedelta(days=1)
    return datetime.combine(morning, DAY_START).timestamp() - now


class BackOff(NamedTuple):
    """No call at all for an hour after a rejected login or a rate limit."""

    code: str
    since: float
    tokens: tuple[int, int] | None  # auth.token_stamp() right after the failure


@dataclass
class _Pause:
    """No call for `seconds` after the last attempt; `failures` counts those in a row."""

    since: float = 0
    seconds: float = 0
    failures: int = 0

    def left(self, now: float) -> float:
        return _left(self.since, self.seconds, now)

    def start(self, now: float, seconds: float) -> None:
        self.since, self.seconds, self.failures = now, seconds, 0

    def failed(self, now: float) -> None:
        self.failures += 1
        self.since, self.seconds = now, _step(FAILURE_PAUSES, self.failures)


@dataclass
class _Day:
    """What happened on one day."""

    date: date
    calls: int = 0
    probes: int = 0  # how many found no sleep
    retries: int = 0  # how many briefs were asked for a report that lacks something
    briefed: bool = False  # a brief was fetched
    failure: str | None = None  # the error code, if the last attempt to get the report failed
    brief: _Pause = field(default_factory=_Pause)
    workouts: _Pause = field(default_factory=_Pause)


class Schedule:
    def __init__(self) -> None:
        self._day = _Day(date.min)
        self._back_off: BackOff | None = None

    def day(self, now: float) -> _Day:
        """Today's state, new on a new day."""
        today = datetime.fromtimestamp(now).date()
        if self._day.date != today:
            self._day = _Day(today)
        return self._day

    # --- when ---

    def brief_wait(self, now: float, record: Record | None) -> float:
        day = self.day(now)
        if record is not None:
            report = record["report"]
            if is_full(report) or (has_sleep(report) and day.retries >= len(RETRY_PAUSES)):
                return math.inf
        # The most one attempt can take, next to the evening list.
        if day.calls + PROBE_CALLS + BRIEF_CALLS + LIST_CALLS > DAILY_CALLS:
            return math.inf
        return max(day.brief.left(now), self._back_off_left(now))

    def list_wait(self, now: float, record: Record | None) -> float:
        """The list is stored with the day's report, so it is not asked for without one."""
        day = self.day(now)
        evening = datetime.combine(day.date, EVENING_LIST).timestamp()
        if now < evening:
            wait = evening - now
            room = day.calls + 2 * LIST_CALLS <= DAILY_CALLS  # this one and the evening's
            if record is not None and record["listed_at"] is None and room:
                wait = min(day.workouts.left(now), wait)
        else:
            if record is None or day.calls + LIST_CALLS > DAILY_CALLS:
                return math.inf
            listed, last = record["listed_at"], record["last_workout"]
            if listed is not None and datetime.fromisoformat(listed).timestamp() >= evening:
                return math.inf
            if last is not None and last["date"] == day.date.isoformat():
                return math.inf
            # Only a failure of this evening counts; its pause lasts until the night.
            wait = day.workouts.left(now) if day.workouts.since >= evening else 0
        return max(wait, self._back_off_left(now))

    def is_due(self, now: float, record: Record | None) -> bool:
        return 0 in (self.brief_wait(now, record), self.list_wait(now, record))

    def next_wait(self, now: float, record: Record | None) -> float:
        """Seconds until something is due in the daytime."""
        waits = self.brief_wait(now, record), self.list_wait(now, record)
        return min(until_daytime(now, wait) for wait in waits)

    def _back_off_left(self, now: float) -> float:
        """New tokens end the wait for a login."""
        held = self._back_off
        if held is None or (held.code == LOGIN_REQUIRED and auth.token_stamp() != held.tokens):
            return 0
        return _left(held.since, BACKOFF_SECONDS, now)

    # --- what happened ---

    def spend(self, now: float, calls: int) -> None:
        """Count calls before they are made; those the D7 cache answers are counted as well."""
        self.day(now).calls += calls

    def no_sleep(self, now: float) -> bool:
        """A probe found no sleep. Whether the brief is to be fetched nevertheless; then that
        call's outcome sets the pause, so that failures in a row are counted."""
        day = self.day(now)
        day.probes += 1
        if day.probes >= FORCED_BRIEF_PROBE and not day.briefed:
            return True
        day.failure = None
        day.brief.start(now, _step(PROBE_PAUSES, day.probes))
        return False

    def got_brief(self, now: float, *, retry: bool) -> None:
        day = self.day(now)
        day.briefed = True
        day.retries += retry
        day.failure = None
        day.brief.start(now, _step(RETRY_PAUSES, day.retries + 1))

    def got_list(self, now: float) -> None:
        self.day(now).workouts.start(now, 0)

    def failed_brief(self, now: float, code: str) -> None:
        day = self.day(now)
        day.failure = code
        self._failed(now, code, day.brief)

    def failed_list(self, now: float, code: str) -> None:
        """Not a `failure`: the report is as good as it was."""
        self._failed(now, code, self.day(now).workouts)

    def _failed(self, now: float, code: str, pause: _Pause) -> None:
        if code == UNAVAILABLE:
            pause.failed(now)
        else:
            # The stamp is taken after the failure: on a 401 the library itself saves refreshed
            # tokens before it raises, and that must not end the back-off. The cost: a login the
            # owner made during this refresh is noticed an hour late.
            self._back_off = BackOff(code, now, auth.token_stamp())

    def connector_answered(self, now: float, *, done: bool) -> None:
        """The connector's brief came from Garmin: it answers again, so the pauses end. A report
        that still lacks something is not asked for again right away."""
        day = self.day(now)
        self._back_off, day.failure = None, None
        day.brief.start(now, 0 if done else RETRY_PAUSES[0])
        day.workouts.start(now, 0)
