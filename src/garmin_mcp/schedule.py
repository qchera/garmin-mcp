"""When the widget may ask Garmin (D11): one or two briefs a day, and few calls until then.

`Schedule` answers one question for each of the two things the widget asks for, the day's brief
and the workout list: in how many seconds is it due (0: now, infinity: not today any more)?
Requests, the timer and the refresh itself all go by these answers.

- Brief: the first clean brief that makes the report full (`is_full`) sets the record's `full_at`;
  one more clean brief `CONFIRM_SECONDS` later corrects a night that was not over yet, and sets
  `finished`. Nothing is asked for a finished day.
- Clean means that Garmin failed for no part. Any other brief is a failure for the schedule, even
  if its other parts were worth storing: it neither finishes the day nor costs a retry.
- Before the night's sleep is there, a refresh only probes for it (`PROBE_PAUSES`). A clean brief
  with the sleep but without something else is followed by `len(RETRY_PAUSES)` more, then the day
  is finished as it is.
- Workout list: once after the day's report is stored, and once from `EVENING_LIST` on, unless
  today's workout is known by then.
- Garmin failed: `FAILURE_PAUSES`, for the brief and the list separately. A rejected login or a
  rate limit stops both for `BACKOFF_SECONDS`.
- At most `DAILY_CALLS` calls a day, with room kept for the evening list. At `DAY_START` the
  pauses and counters start anew; what was asked before it (only for requests that had nothing to
  show) may take `NIGHT_CALLS` of them.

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
# From this probe on the brief is fetched even without sleep, until a clean one succeeds: a night
# without the watch may still have a readiness score. Not before DAY_START: the night is not over.
FORCED_BRIEF_PROBE = 6
# The pause before the 1st and the 2nd retry of a report that lacks something.
RETRY_PAUSES = (30 * MINUTE, HOUR)
# How long after the first full report the confirming brief is fetched.
CONFIRM_SECONDS = 2 * HOUR
BACKOFF_SECONDS = HOUR

DAILY_CALLS = 30
NIGHT_CALLS = 15  # of them before DAY_START; a normal day needs the other half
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
    """Complete and with the body battery: no value the verdict needs is missing."""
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
    """What happened on one day, before 07:00 (`early`) or since then."""

    date: date
    early: bool = False
    calls: int = 0  # the whole date's
    probes: int = 0  # how many found no sleep
    lacking: int = 0  # how many clean briefs left the report without something
    briefed: bool = False  # a clean brief was fetched
    failure: str | None = None  # the error code, if the last attempt to get the report failed
    brief: _Pause = field(default_factory=_Pause)
    workouts: _Pause = field(default_factory=_Pause)


class Schedule:
    def __init__(self) -> None:
        self._day = _Day(date.min)
        self._back_off: BackOff | None = None

    def day(self, now: float) -> _Day:
        """Today's state, new on a new day and, but for the calls made, at 07:00."""
        local = datetime.fromtimestamp(now)
        today, early = local.date(), local.time() < DAY_START
        if (self._day.date, self._day.early) != (today, early):
            calls = self._day.calls if self._day.date == today else 0
            self._day = _Day(today, early, calls)
        return self._day

    # --- when ---

    def brief_wait(self, now: float, record: Record | None) -> float:
        day = self.day(now)
        if record is not None and record["finished"]:
            return math.inf
        # The most one attempt can take, next to the evening list.
        most = NIGHT_CALLS if day.early else DAILY_CALLS
        if day.calls + PROBE_CALLS + BRIEF_CALLS + LIST_CALLS > most:
            return math.inf
        return max(day.brief.left(now), self._confirm_left(now, record), self._back_off_left(now))

    @staticmethod
    def _confirm_left(now: float, record: Record | None) -> float:
        """Seconds until a clean brief is the confirming one; 0 also before the first full one."""
        if record is None or record["full_at"] is None:
            return 0
        return _left(datetime.fromisoformat(record["full_at"]).timestamp(), CONFIRM_SECONDS, now)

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
        if day.probes >= FORCED_BRIEF_PROBE and not day.briefed and not day.early:
            return True
        day.failure = None
        day.brief.start(now, _step(PROBE_PAUSES, day.probes))
        return False

    def got_brief(self, now: float, record: Record) -> Record:
        """A clean brief is stored in `record`; returns the record with the day's progress."""
        day = self.day(now)
        day.briefed, day.failure = True, None
        if is_full(record["report"]):
            day.brief.start(now, 0)
            return self._got_full(now, record)
        day.lacking += has_sleep(record["report"])
        day.brief.start(now, _step(RETRY_PAUSES, max(day.lacking, 1)))
        return {**record, "finished": day.lacking > len(RETRY_PAUSES)}

    def _got_full(self, now: float, record: Record) -> Record:
        """The first full report of the day, the confirming one, or one in between."""
        if record["full_at"] is None:
            full_at = datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")
            return {**record, "full_at": full_at, "finished": False}
        if self._confirm_left(now, record) == 0:
            return {**record, "finished": True}
        return record

    def got_parts(self, now: float) -> None:
        """Garmin failed for a part of the brief, but the others brought something new: tried
        again as after a failure, though the report is not worse than it was."""
        day = self.day(now)
        day.failure = None
        day.brief.failed(now)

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

    def connector_answered(self, now: float, record: Record, *, clean: bool) -> Record:
        """The connector's brief came from Garmin: it answers again, so the pauses end. A clean
        one with a full report counts like the widget's own; otherwise the widget does not ask
        again right away. Returns the record with the day's progress."""
        day = self.day(now)
        counts = clean and is_full(record["report"])
        self._back_off, day.failure = None, None
        day.brief.start(now, 0 if counts else RETRY_PAUSES[0])
        day.workouts.start(now, 0)
        return self._got_full(now, record) if counts else record
