"""When the widget may ask Garmin (D11, 16.12.2026): a brief and its confirmation, few calls else.

The rules and the table of the simulated day are in docs/journal/feat-ios-widget.md. Every number
and workout name here is synthetic.
"""

import asyncio
import json
import math
import time
from datetime import datetime, timedelta

import pytest
from test_widget import (
    BRIEF_METHODS,
    CYCLE,
    HOUR,
    OUTAGE,
    RATE_LIMIT,
    REJECTED,
    TODAY,
    YESTERDAY,
    activity,
    broken_record,
    clock,  # noqa: F401 - fixtures
    day,  # noqa: F401
    no_refresh_outlives_the_test,  # noqa: F401
    report_dir,  # noqa: F401
    run_loop,
    settle,
    stored,
    write_records,
)

from garmin_mcp import cache, reports, widget
from garmin_mcp.schedule import DAILY_CALLS, Schedule

# ruff: noqa: F811 - the fixtures imported above are used as arguments

SYNCED = {"score": 80, "sleep_min": 430, "hrv": 70, "battery": 90}
NOT_SYNCED = dict.fromkeys(SYNCED)
PROBE = ["get_sleep_data"]
LIST = ["get_activities_by_date"]
EARLY = {"score": 45, "sleep_min": 250, "hrv": 70, "battery": 50}  # a night not over yet
READINESS = "get_training_readiness_range"
SUMMARY = "get_user_summary"


def at(hour, minute=0):
    return datetime(2026, 1, 15, hour, minute)


SYNC = at(8)


def set_data(day, values):
    for name, value in values.items():
        setattr(day, name, value)


def summary_fails_for(day, asked):
    answer = day.garmin.responses[SUMMARY]
    day.garmin.responses[SUMMARY] = lambda d: OUTAGE if d == asked else answer(d)


def new_widget(directory=None):
    return widget.Widget(CYCLE, reports.ReportStore(directory))


def ask(service):
    """The answer after the refresh this request starts, if one is due."""
    asyncio.run(service.answer())
    settle()
    return asyncio.run(service.answer())


def answer_or_nothing(service):
    try:
        return asyncio.run(service.answer())
    except widget.Unavailable:
        return {"verdict": None, "trained_today": None}


def tick(service):
    service.start_refresh()
    settle()


@pytest.fixture
def yesterday(day, clock, report_dir):
    """A normal previous day is stored; now it is 07:00 and the watch has not synced."""
    clock.now = datetime(2026, 1, 14, 9, 0)
    ask(new_widget(report_dir))
    day.garmin.calls.clear()
    clock.now = at(7)
    set_data(day, NOT_SYNCED)


@pytest.fixture
def service(yesterday, report_dir):
    return new_widget(report_dir)


def calls_at(service, day, clock, minutes):
    """Every minute for `minutes` the timer and a request may ask: [(HH:MM, methods)]."""
    seen = []
    for _ in range(minutes):
        before = len(day.garmin.calls)
        tick(service)
        answer_or_nothing(service)
        settle()
        if new := [call[0] for call in day.garmin.calls[before:]]:
            seen.append((clock.now.strftime("%H:%M"), new))
        clock.forward(minutes=1)
    return seen


def brief_times(seen):
    return [time for time, methods in seen if READINESS in methods]


# --- the simulated day ----------------------------------------------------------------------


def simulate(
    day,
    clock,
    *,
    phone=30,
    sync=SYNC,
    data=SYNCED,
    fail=None,
    workout=None,
    first_start=False,
    events=None,
):
    """Minute by minute 00:00-24:00 after a normal day (or, with `first_start`, with nothing
    stored), as the timer and the phone (every `phone` minutes, every 15 while there is no
    verdict) ask. `events`: {time: what happens to `day` then}."""
    service = new_widget()
    if not first_start:
        clock.now = datetime(2026, 1, 14, 22, 0)
        asyncio.run(service.answer())
        settle()
    day.garmin.calls.clear()
    clock.now = at(0)
    timer, request = at(0), at(0, 1)
    if fail is not None:
        day.down(fail)
    night, shown, trained = 0, None, None
    while clock.now < at(0) + timedelta(days=1):
        if clock.now == at(0):
            set_data(day, NOT_SYNCED)
        if clock.now == sync:
            set_data(day, data)
        if events and clock.now in events:
            events[clock.now](day)
        if clock.now == workout:
            day.activities = [activity("B1", TODAY), *day.activities]
        before = len(day.garmin.calls)
        if phone and clock.now >= request:
            body = answer_or_nothing(service)
            settle()
            request = clock.now + timedelta(minutes=phone if body["verdict"] else 15)
            shown = shown or (body["verdict"] and clock.now)
            trained = trained or (body["trained_today"] and clock.now)
        if clock.now >= timer:
            tick(service)
            timer = clock.now + timedelta(seconds=service.next_delay())
        if not 7 <= clock.now.hour < 23:
            night += len(day.garmin.calls) - before
        clock.forward(minutes=1)
    return {
        "total": len(day.garmin.calls),
        "night": night,
        "briefs": day.briefs(),
        "lists": day.lists(),
        "shown": shown,
        "trained": trained,
    }


@pytest.mark.parametrize(
    ("scenario", "most", "briefs", "lists"),
    [
        pytest.param({"phone": None}, 14, 2, 2, id="timer-only"),
        pytest.param({}, 14, 2, 2, id="normal"),
        pytest.param(
            {"sync": at(6), "data": EARLY, "events": {at(8): lambda day: set_data(day, SYNCED)}},
            12,
            2,
            2,
            id="partial-night",
        ),
        pytest.param({"data": {**SYNCED, "battery": None}}, 20, 3, 2, id="no-body-battery"),
        pytest.param({"data": {**SYNCED, "hrv": None}}, 20, 3, 2, id="no-hrv"),
        pytest.param({"sync": None}, 20, 1, 2, id="watch-not-worn"),
        pytest.param(
            {
                "sync": at(11),
                "events": {
                    at(0, 1): lambda day: set_data(day, {"score": 33}),
                    at(11): lambda day: day.down(methods=[READINESS]),
                    at(11, 15): lambda day: day.up(),
                },
            },
            30,
            4,
            2,
            id="finding-1-readiness-fails-once",
        ),
        pytest.param(
            {
                "sync": at(6),
                "events": {
                    at(6): lambda day: summary_fails_for(day, TODAY),
                    at(9): lambda day: day.up(),
                },
            },
            30,
            5,
            2,
            id="finding-2-summary-fails-until-9",
        ),
        pytest.param(
            {
                "sync": at(6),
                "events": {
                    at(6): lambda day: summary_fails_for(day, YESTERDAY),
                    at(7, 15): lambda day: day.up(),
                },
            },
            20,
            3,
            2,
            id="finding-3-yesterday-fails-once",
        ),
        pytest.param({"fail": OUTAGE}, 10, 0, 0, id="outage"),
        pytest.param({"fail": RATE_LIMIT}, 17, 0, 0, id="429"),
    ],
)
def test_calls_of_a_simulated_day(day, clock, request, scenario, most, briefs, lists):
    result = simulate(day, clock, **scenario)

    print(f"\nLOAD {request.node.callspec.id}: {result}")
    assert result["night"] == 0
    assert result["total"] <= most <= DAILY_CALLS
    assert (result["briefs"], result["lists"]) == (briefs, lists)


def test_calls_of_a_first_start_at_midnight(day, clock):
    """Finding 4: the phone also asks at night, and the watch syncs at 08:05 as usual."""
    result = simulate(day, clock, first_start=True, sync=at(8, 5))

    print(f"\nLOAD finding-4-first-start: {result}")
    assert 0 < result["night"] <= 8
    assert result["total"] <= DAILY_CALLS
    assert (result["briefs"], result["lists"]) == (2, 2)
    assert at(8, 30) <= result["shown"] <= at(8, 50)


@pytest.mark.parametrize("phone", [None, 30])
def test_a_forced_brief_failing_all_day_stays_under_the_cap(day, clock, phone):
    day.down(methods=[name for name in BRIEF_METHODS if name != "get_sleep_data"])

    result = simulate(day, clock, phone=phone, sync=None)

    print(f"\nLOAD watch not worn, the brief fails, phone={phone}: {result}")
    assert result["night"] == 0
    assert result["briefs"] > 1
    assert result["total"] <= DAILY_CALLS


@pytest.mark.parametrize("phone", [None, 30])
def test_one_part_failing_all_day_stays_under_the_cap(day, clock, phone):
    clock.now = datetime(2026, 1, 14, 22, 0)
    day.down(methods=["get_hrv_data_range"])

    result = simulate(day, clock, phone=phone)

    print(f"\nLOAD hrv endpoint fails, phone={phone}: {result}")
    assert result["total"] <= DAILY_CALLS
    assert result["lists"] == 2  # the evening one has its place in the cap


def test_a_late_sync_and_an_evening_workout_show_up(day, clock):
    result = simulate(day, clock, sync=at(9, 40), workout=at(18))

    assert at(9, 40) < result["shown"] <= at(10, 15)  # asked at 10:00, seen by the next request
    assert at(22, 30) <= result["trained"] <= at(23)


# --- once a day -----------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
def test_after_the_confirming_brief_the_day_makes_no_call_until_the_evening(
    service, day, clock, report_dir, restart
):
    set_data(day, SYNCED)
    body = ask(service)
    assert len(day.garmin.calls) == 6  # the probe's sleep answer is reused by the brief
    if restart:
        service = new_widget(report_dir)
    cache.clear()

    seen = calls_at(service, day, clock, 15 * 60 + 31)
    assert [time for time, _ in seen] == ["09:00", "22:30"]
    assert (len(seen[0][1]), seen[1][1]) == (5, LIST)  # the brief needs no probe any more
    later = ask(service)
    confirmed = at(9).astimezone().isoformat(timespec="seconds")
    assert later == {**body, "generated_at": confirmed, "trained_today": False}
    assert later["stale"] is False


def test_a_connector_brief_is_the_first_of_the_day(service, day, clock, report_dir):
    set_data(day, SYNCED)
    service.record_brief(widget.health.get_daily_brief(TODAY))
    day.garmin.calls.clear()

    assert calls_at(service, day, clock, 120) == [("07:00", LIST)]
    assert brief_times(calls_at(service, day, clock, 12 * 60)) == ["09:00"]

    # A later one still updates the report.
    day.score = 75
    service.record_brief(widget.health.get_daily_brief(TODAY))
    assert ask(service)["readiness"]["score"] == 75


# --- probing for the night's sleep ----------------------------------------------------------


def test_probes_before_the_watch_syncs(service, day, clock):
    day.score = 33  # readiness can exist before the sleep does

    seen = calls_at(service, day, clock, 14 * 60)

    times = ["07:00", "07:30", "08:00", "08:30", "09:00", "09:30"]
    times += ["10:00", "11:00", "14:00", "17:00", "20:00"]
    assert [time for time, _ in seen] == times
    assert [methods for time, methods in seen if time != "09:30"] == [PROBE] * 10
    sixth = dict(seen)["09:30"]
    assert sixth[0] == "get_sleep_data"
    assert set(sixth) == {*BRIEF_METHODS, *LIST}
    body = ask(service)
    assert (body["readiness"]["score"], body["sleep"]["total_min"]) == (33, None)


def test_waiting_for_the_watch_is_not_a_garmin_failure(service, yesterday):
    body = ask(service)

    assert (body["stale"], body["verdict"], body["next_workout"]) == (False, None, "B1")
    assert body["previous"]["date"] == YESTERDAY


def test_waiting_for_the_watch_with_nothing_stored_is_an_empty_report(day, clock):
    set_data(day, NOT_SYNCED)

    body = ask(new_widget())

    assert (body["date"], body["stale"], body["verdict"], body["previous"]) == (
        TODAY,
        False,
        None,
        None,
    )


def test_data_after_the_forced_brief_is_taken(service, day, clock):
    calls_at(service, day, clock, 3 * 60 + 30)
    set_data(day, SYNCED)
    clock.now = at(11)

    assert ask(service)["verdict"] == "hard"


def forced_briefs(seen):
    return [time for time, methods in seen if set(BRIEF_METHODS) <= set(methods)]


def test_a_failed_forced_brief_is_tried_again_until_one_succeeds(service, day, clock):
    """A night without the watch: the score is there, but Garmin fails at the 6th probe."""
    day.score = 33
    clock.now = at(7)
    seen = calls_at(service, day, clock, 2 * 60 + 25)
    day.down(methods=[name for name in BRIEF_METHODS if name != "get_sleep_data"])
    seen += calls_at(service, day, clock, 10)
    assert ask(service)["stale"] is True
    day.up()
    seen += calls_at(service, day, clock, 12 * 60)

    assert forced_briefs(seen) == ["09:30", "10:00"]
    later = [methods for time, methods in seen if time > "10:00"]
    assert later == [PROBE] * len(later) != []
    body = ask(service)
    assert (body["readiness"]["score"], body["stale"]) == (33, False)


def test_pauses_grow_while_the_forced_brief_fails(service, day, clock):
    """The probes that do answer in between do not reset them; then the cap stops it."""
    day.down(methods=[name for name in BRIEF_METHODS if name != "get_sleep_data"])

    seen = calls_at(service, day, clock, 16 * 60)

    assert forced_briefs(seen) == ["09:30", "10:00", "11:00", "14:00"]
    assert len(day.garmin.calls) <= DAILY_CALLS


# --- a report that lacks something ----------------------------------------------------------


@pytest.mark.parametrize("missing", ["score", "hrv", "battery"])
def test_an_incomplete_report_is_retried_twice(service, day, clock, missing):
    set_data(day, {**SYNCED, missing: None})

    seen = calls_at(service, day, clock, 15 * 60)

    assert [time for time, _ in seen] == ["07:00", "07:30", "09:00"]
    assert day.briefs() == 3


def test_a_retry_that_completes_the_report_is_the_first_full_one(service, day, clock):
    set_data(day, {**SYNCED, "battery": None})
    ask(service)
    day.battery = 90

    assert [time for time, _ in calls_at(service, day, clock, 15 * 60)] == ["07:30", "09:30"]
    assert ask(service)["verdict"] == "hard"


# --- review of PR 7: when the day is finished -------------------------------------------------


def test_a_partial_night_is_corrected_by_the_confirming_brief(service, day, clock):
    set_data(day, EARLY)
    seen = calls_at(service, day, clock, 60)
    assert ask(service)["verdict"] == "moderate"
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 15 * 60)

    assert brief_times(seen) == ["07:00", "09:00"]
    body = ask(service)
    assert (body["verdict"], body["sleep"]["total_min"], body["body_battery"]) == ("hard", 430, 90)


def test_a_score_kept_from_before_the_night_is_replaced(service, day, clock):
    """Finding 1: the forced brief at 09:30 stored it; at 11:00 only readiness fails."""
    day.score = 33
    seen = calls_at(service, day, clock, 3 * 60 + 30)
    set_data(day, SYNCED)
    day.down(methods=[READINESS])
    seen += calls_at(service, day, clock, 45)
    assert ask(service)["readiness"]["score"] == 33
    day.up()
    seen += calls_at(service, day, clock, 11 * 60 + 45)

    assert brief_times(seen) == ["09:30", "11:00", "11:30", "13:30"]
    body = ask(service)
    assert (body["readiness"]["score"], body["verdict"], body["stale"]) == (80, "hard", False)
    assert len(day.garmin.calls) <= DAILY_CALLS


def test_a_failed_summary_of_today_is_a_failure(service, day, clock):
    """Finding 2: not a missing body battery, so it costs no retry and no extra call."""
    set_data(day, SYNCED)
    summary_fails_for(day, TODAY)
    seen = calls_at(service, day, clock, 1)
    assert len(day.garmin.calls) == 6
    assert ask(service)["stale"] is False  # the rest of the report is new
    seen += calls_at(service, day, clock, 119)
    assert ask(service)["stale"] is True
    day.up()
    seen += calls_at(service, day, clock, 13 * 60)

    assert brief_times(seen) == ["07:00", "07:30", "08:30", "11:30", "13:30"]
    body = ask(service)
    assert (body["body_battery"], body["verdict"], body["stale"]) == (90, "hard", False)


def test_failed_briefs_leave_both_retries_of_missing_data(service, day, clock):
    set_data(day, {**SYNCED, "battery": None})
    summary_fails_for(day, TODAY)
    seen = calls_at(service, day, clock, 10)
    day.up()
    seen += calls_at(service, day, clock, 14 * 60)

    assert brief_times(seen) == ["07:00", "07:30", "08:00", "09:30"]


def test_a_failed_summary_of_yesterday_is_retried_and_is_not_stale(service, day, clock):
    """Finding 3."""
    set_data(day, SYNCED)
    summary_fails_for(day, YESTERDAY)
    seen = calls_at(service, day, clock, 45)
    body = ask(service)
    assert (body["verdict"], body["stale"], body["yesterday"]["steps"]) == ("hard", False, None)
    day.up()
    seen += calls_at(service, day, clock, 14 * 60)

    assert brief_times(seen) == ["07:00", "07:30", "08:30", "10:30"]
    assert ask(service)["yesterday"]["steps"] == 1


def test_a_failed_confirming_brief_is_tried_again(service, day, clock):
    set_data(day, EARLY)
    seen = calls_at(service, day, clock, 119)
    day.down(methods=["get_sleep_data"])
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 10)
    day.up()
    seen += calls_at(service, day, clock, 12 * 60)

    assert brief_times(seen) == ["07:00", "09:00", "09:30"]
    assert ask(service)["sleep"]["total_min"] == 430


def test_an_incomplete_confirming_brief_keeps_the_full_report(service, day, clock):
    set_data(day, SYNCED)
    seen = calls_at(service, day, clock, 60)
    set_data(day, {**SYNCED, "score": 60, "hrv": None})
    seen += calls_at(service, day, clock, 14 * 60)

    assert brief_times(seen) == ["07:00", "09:00"]
    body = ask(service)
    assert (body["readiness"]["score"], body["hrv"]["last_night"]) == (80, 70)


@pytest.mark.parametrize(
    ("restart", "briefs"), [(at(7, 30), ["09:00"]), (at(9, 30), [])], ids=["before", "after"]
)
def test_a_restart_repeats_neither_brief(service, day, clock, report_dir, restart, briefs):
    set_data(day, SYNCED)
    calls_at(service, day, clock, (restart - at(7)).seconds // 60)
    cache.clear()

    assert brief_times(calls_at(new_widget(report_dir), day, clock, 12 * 60)) == briefs


def test_a_restart_does_not_retry_what_was_given_up(service, day, clock, report_dir):
    set_data(day, {**SYNCED, "battery": None})
    calls_at(service, day, clock, 2 * 60 + 1)
    cache.clear()

    assert brief_times(calls_at(new_widget(report_dir), day, clock, 12 * 60)) == []


@pytest.mark.parametrize(
    ("connector", "briefs"),
    [(at(8, 45), ["09:00"]), (at(9), [])],
    ids=["too-early", "late-enough"],
)
def test_a_connector_brief_can_be_the_confirming_one(
    service, day, clock, report_dir, connector, briefs
):
    set_data(day, EARLY)
    ask(service)
    clock.now = connector
    set_data(day, SYNCED)
    service.record_brief(widget.health.get_daily_brief(TODAY))

    assert ask(service)["verdict"] == "hard"
    assert brief_times(calls_at(service, day, clock, 12 * 60)) == briefs


def test_a_connector_brief_out_of_the_cache_confirms_nothing(service, day, clock):
    set_data(day, SYNCED)
    ask(service)
    clock.forward(minutes=5)
    service.record_brief(widget.health.get_daily_brief(TODAY))

    assert brief_times(calls_at(service, day, clock, 12 * 60)) == ["09:00"]


@pytest.mark.parametrize("failing", [TODAY, YESTERDAY, None])
def test_a_connector_brief_that_may_lack_a_part_finishes_nothing(service, day, clock, failing):
    """Its output does not say that today's summary failed, so without a body battery it does not
    count, whether Garmin failed (TODAY) or has none (None)."""
    set_data(day, SYNCED)
    ask(service)
    clock.now = at(10)
    if failing is None:
        day.battery = None
    else:
        summary_fails_for(day, failing)
    service.record_brief(widget.health.get_daily_brief(TODAY))
    day.up()
    set_data(day, SYNCED)

    assert brief_times(calls_at(service, day, clock, 10 * 60)) == ["10:30"]


def test_night_requests_leave_the_morning_its_probes(day, clock):
    """Finding 4: nothing is stored, and the phone asks from 00:30 on."""
    set_data(day, NOT_SYNCED)
    clock.now = at(0, 30)
    service = new_widget()
    night = calls_at(service, day, clock, 6 * 60 + 30)
    assert night != []
    assert [methods for _, methods in night] == [PROBE] * len(night)
    seen = calls_at(service, day, clock, 65)
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 15 * 60)

    assert [time for time, _ in seen] == ["07:00", "07:30", "08:00", "08:30", "10:30", "22:30"]
    assert len(day.garmin.calls) <= DAILY_CALLS


def test_failures_at_night_leave_the_morning_enough_calls(day, clock):
    """The sleep is there, but every brief hits a rate limit until 07:00."""
    set_data(day, SYNCED)
    day.down(RATE_LIMIT, methods=[name for name in BRIEF_METHODS if name != "get_sleep_data"])
    clock.now = at(0)
    service = new_widget()
    assert calls_at(service, day, clock, 7 * 60) != []
    day.up()
    seen = calls_at(service, day, clock, 16 * 60)

    assert seen[0][0] == "07:00"
    assert seen[-1] == ("22:30", LIST)
    assert len(brief_times(seen)) == 2
    assert len(day.garmin.calls) <= DAILY_CALLS


# --- review of PR 7, round 2 ------------------------------------------------------------------


@pytest.mark.parametrize(
    "times", [[at(4, 30)], [at(3), at(5, 10)], [at(3), at(7, 30)]], ids=["one", "two", "and-7:30"]
)
def test_a_connector_brief_at_night_does_not_start_the_confirmation(service, day, clock, times):
    """The two hours count from 07:00 at the earliest, so nothing finishes the day before 09:00."""
    set_data(day, EARLY)
    for moment in times:
        clock.now = moment
        service.record_brief(widget.health.get_daily_brief(TODAY))
    clock.now = max(at(7), clock.now)
    seen = calls_at(service, day, clock, (at(8, 45) - clock.now).seconds // 60)
    assert brief_times(seen) == []
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 12 * 60)

    assert brief_times(seen) == ["09:00"]
    body = ask(service)
    assert (body["sleep"]["total_min"], body["verdict"]) == (430, "hard")


def test_a_night_first_start_is_confirmed_at_nine(day, clock):
    set_data(day, EARLY)
    clock.now = at(4)
    service = new_widget()
    seen = calls_at(service, day, clock, 4 * 60 + 45)
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 12 * 60)

    assert brief_times(seen) == ["04:00", "09:00"]
    assert ask(service)["sleep"]["total_min"] == 430


@pytest.mark.parametrize("missing", ["score", "hrv", "battery"])
def test_the_last_retry_confirms_a_partial_night_that_lacks_something(service, day, clock, missing):
    set_data(day, {**EARLY, missing: None})
    seen = calls_at(service, day, clock, 105)
    set_data(day, {**SYNCED, missing: None})
    seen += calls_at(service, day, clock, 12 * 60)

    assert brief_times(seen) == ["07:00", "07:30", "09:00"]
    assert ask(service)["sleep"]["total_min"] == 430


def test_a_last_retry_that_fills_the_report_is_confirmed(service, day, clock):
    set_data(day, {**EARLY, "hrv": None})
    seen = calls_at(service, day, clock, 105)
    set_data(day, SYNCED)
    seen += calls_at(service, day, clock, 12 * 60)

    assert brief_times(seen) == ["07:00", "07:30", "09:00", "11:00"]
    assert ask(service)["verdict"] == "hard"


def test_a_connector_brief_does_not_bring_the_last_retry_forward(service, day, clock):
    set_data(day, {**EARLY, "hrv": None})
    calls_at(service, day, clock, 35)
    service.record_brief(widget.health.get_daily_brief(TODAY))

    assert brief_times(calls_at(service, day, clock, 12 * 60)) == ["09:00"]


@pytest.mark.parametrize(
    ("error", "code"), [(REJECTED, "login_required"), (RATE_LIMIT, "rate_limited")]
)
@pytest.mark.parametrize("start", [at(6, 50), at(0) - timedelta(minutes=10)], ids=["7:00", "0:00"])
def test_a_back_off_keeps_its_code_when_the_counters_start_anew(day, clock, error, code, start):
    clock.now = start
    day.down(error)
    service = new_widget()
    for _ in range(59):
        with pytest.raises(widget.Unavailable) as caught:
            asyncio.run(service.answer())
        settle()
        assert caught.value.code == code, clock.now
        clock.forward(minutes=1)
    assert len(day.garmin.calls) == 1


@pytest.mark.parametrize(("spent", "wait"), [(24, 0), (25, math.inf)])
def test_a_confirming_brief_that_just_fits_the_cap_is_made(spent, wait):
    """It needs no probe: 5 calls, and one is kept for the evening list."""
    now = at(12).timestamp()
    report = {"sleep": {"total_min": 430}}
    record = {
        **reports.new_record(report, None),
        "full_at": at(8).astimezone().isoformat(timespec="seconds"),
    }
    schedule = Schedule()
    schedule.spend(now, spent)

    assert schedule.brief_wait(now, record) == wait
    assert schedule.brief_wait(now, None) == math.inf  # this one would probe


def test_the_night_cap_holds_the_brief_only_until_seven():
    now = at(5).timestamp()
    schedule = Schedule()
    schedule.spend(now, 10)

    assert schedule.brief_wait(now, None) == 2 * HOUR
    assert schedule.next_wait(now, None) == 2 * HOUR


# --- failures -------------------------------------------------------------------------------


def test_pauses_grow_while_garmin_fails(service, day, clock):
    day.down()

    seen = calls_at(service, day, clock, 8 * 60)

    assert seen == [(time, PROBE) for time in ("07:00", "07:30", "08:30", "11:30", "14:30")]
    assert ask(service)["stale"] is True


def test_a_new_day_starts_over(day, clock, report_dir):
    """Its pauses start from 30 minutes, and yesterday's failure does not mark it stale."""
    clock.now = datetime(2026, 1, 14, 9, 0)
    day.battery = None
    service = new_widget(report_dir)
    ask(service)
    day.down()
    clock.forward(hours=10)
    calls_at(service, day, clock, 3 * 60)
    assert ask(service)["stale"] is True

    clock.now = at(0, 1)
    assert ask(service)["stale"] is False
    clock.now = at(7)
    seen = calls_at(service, day, clock, 60)
    assert [time for time, _ in seen] == ["07:00", "07:30"]


def test_a_failed_list_is_retried_alone_and_is_not_stale(service, day, clock):
    set_data(day, SYNCED)
    day.down(methods=LIST)

    seen = calls_at(service, day, clock, 5 * 60)

    assert brief_times(seen) == ["07:00", "09:00"]
    lists = [(time, methods) for time, methods in seen if time not in ("07:00", "09:00")]
    assert lists == [("07:30", LIST), ("08:30", LIST), ("11:30", LIST)]
    body = ask(service)
    assert (body["verdict"], body["stale"], body["trained_today"]) == ("hard", False, None)
    assert body["next_workout"] == "B1"


def test_a_connector_brief_ends_the_pauses(service, day, clock):
    day.down()
    for _ in range(3):
        ask(service)
        clock.forward(hours=1)
    day.up()
    set_data(day, SYNCED)
    service.record_brief(widget.health.get_daily_brief(TODAY))

    body = ask(service)

    assert (body["verdict"], body["stale"], body["trained_today"]) == ("hard", False, False)


def test_the_cap_holds_whatever_resets_the_pauses(service, day, clock):
    """Here the connector's briefs, again and again."""
    set_data(day, {**SYNCED, "battery": None})
    ask(service)
    day.garmin.responses["get_hrv_data_range"] = OUTAGE
    day.garmin.responses["get_activities_by_date"] = OUTAGE
    record = reports.new_record(
        {"readiness": {"score": 1}, "sleep": {"total_min": 1}, "hrv": {"last_night": 1}}, None
    )
    record["report"]["body_battery"] = 1
    for _ in range(100):
        service._schedule.connector_answered(clock.now.timestamp(), record, clean=True)
        clock.forward(minutes=5)
        tick(service)
        cache.clear()

    assert 20 < len(day.garmin.calls) < DAILY_CALLS

    clock.now = at(22, 30)
    day.up()
    calls = len(day.garmin.calls)
    tick(service)
    assert len(day.garmin.calls) == calls + 1 <= DAILY_CALLS


@pytest.mark.parametrize("back", [timedelta(minutes=5), timedelta(days=1)])
def test_a_clock_set_back_does_not_stop_or_flood(day, clock, back):
    """The pause that began at 12:00, now in the future, is dropped; the next one holds."""
    clock.now = at(12)
    day.down()
    service = new_widget()
    tick(service)
    clock.now -= back
    day.garmin.calls.clear()

    made = []
    for _ in range(25):
        tick(service)
        made.append(len(day.garmin.calls))
        clock.forward(minutes=1)

    assert made == [1] * 25  # at once, and then not again


# --- night ----------------------------------------------------------------------------------


@pytest.mark.parametrize("now", [at(0, 1), at(6, 59), at(23), at(23, 59)])
def test_no_call_at_night(service, day, clock, now):
    clock.now = now
    set_data(day, SYNCED)

    body = asyncio.run(service.answer())

    assert day.garmin.calls == []
    assert (body["stale"], body["verdict"]) == (False, None)
    assert service.start_refresh() is None


def test_a_request_at_night_with_nothing_stored_asks(day, clock):
    clock.now = at(3)
    service = new_widget()
    assert service.start_refresh() is None  # the timer waits for the morning

    assert ask(service)["verdict"] == "hard"


# --- the evening workout list ---------------------------------------------------------------


@pytest.fixture
def done(service, day, clock):
    """The morning's report, its confirmation and the list are stored; it is 18:00."""
    set_data(day, SYNCED)
    ask(service)
    clock.now = at(9)
    ask(service)
    clock.now = at(18)
    day.garmin.calls.clear()
    return service


def test_todays_workout_shows_from_the_evening_list(done, day, clock):
    day.activities = [activity("B1", TODAY, time="18:00:00")]

    assert calls_at(done, day, clock, 12 * 60) == [("22:30", LIST)]

    clock.now = at(23, 30)
    body = ask(done)
    assert (body["trained_today"], body["next_workout"]) == (True, "A2")


def test_the_timer_wakes_for_the_evening_list(done, day, clock):
    assert run_loop(done, clock, 2) == [4.5 * HOUR, 8.5 * HOUR]
    assert [call[0] for call in day.garmin.calls] == LIST


def test_no_evening_list_when_todays_workout_is_known(service, day, clock):
    set_data(day, SYNCED)
    day.activities = [activity("B1", TODAY, time="06:00:00")]
    ask(service)
    clock.now = at(9)
    ask(service)
    clock.now = at(22)
    day.garmin.calls.clear()

    assert calls_at(service, day, clock, 60) == []


@pytest.mark.parametrize(("asked", "expected"), [(True, []), (False, [("22:45", LIST)])])
def test_evening_list_and_a_restart(done, day, clock, report_dir, asked, expected):
    clock.now = at(22, 30)
    if asked:
        tick(done)
        day.garmin.calls.clear()
    clock.now = at(22, 45)

    assert calls_at(new_widget(report_dir), day, clock, 30) == expected


def test_a_failed_evening_list_changes_nothing_and_is_not_repeated(done, day, clock):
    before = ask(done)
    day.down()
    clock.now = at(22)

    assert calls_at(done, day, clock, 120) == [("22:30", LIST)]
    clock.now = at(23, 30)
    assert ask(done) == before
    assert before["stale"] is False


def test_earlier_failures_do_not_cost_the_evening_list(service, day, clock):
    set_data(day, SYNCED)
    day.down(methods=LIST)
    clock.now = at(17)
    calls_at(service, day, clock, 5 * 60 + 29)  # failed at 17:00, 17:30, 18:30, 21:30
    day.up()

    assert calls_at(service, day, clock, 31) == [("22:30", LIST)]


def test_no_evening_list_without_a_report_of_today(service, day, clock):
    """There is no record to attach it to; the next morning's list brings the workout."""
    day.down()
    clock.now = at(22)

    assert [methods for _, methods in calls_at(service, day, clock, 60)] == [PROBE, PROBE]


def test_the_timer_is_up_at_2230_for_a_report_the_connector_brings(service, day, clock):
    clock.now = at(20, 30)
    day.down(methods=PROBE)
    for _ in range(3):
        service._schedule.failed_brief(clock.now.timestamp(), "unavailable")

    assert service.next_delay() == 2 * HOUR


def test_trained_today_false_is_claimed_for_an_hour_after_the_list(service, day, clock):
    set_data(day, SYNCED)
    assert ask(service)["trained_today"] is False
    clock.forward(minutes=59)
    assert ask(service)["trained_today"] is False
    clock.forward(minutes=2)
    assert ask(service)["trained_today"] is None
    assert ask(service)["last_workout"]["name"] == "A1"


# --- the fields added on 16.12.2026 ---------------------------------------------------------

STAGES = {"deepSleepSeconds": 5400, "lightSleepSeconds": 15000, "remSleepSeconds": 5400}
SLEEP = {"total_min": 430, "score": 82, "deep_min": 90, "light_min": 250, "rem_min": 90}
NO_SLEEP = dict.fromkeys(SLEEP)


@pytest.fixture
def detailed(day):
    """Garmin's answers with sleep stages, resting HR and yesterday's summary."""
    night = day.garmin.responses["get_sleep_data"]

    def sleep_data(asked):
        raw = night(asked)
        if raw is None:
            return None
        return {"dailySleepDTO": {**raw["dailySleepDTO"], **STAGES}, "restingHeartRate": 51}

    day.summary = {"totalSteps": 8000, "averageStressLevel": 31}
    day.garmin.responses.update(
        get_sleep_data=sleep_data,
        get_user_summary=lambda asked: {**day.summary, "bodyBatteryAtWakeTime": day.battery},
    )


def test_new_fields_of_the_report(detailed, day, clock, report_dir):
    service = new_widget(report_dir)

    body = ask(service)

    assert body["sleep"] == SLEEP
    assert body["resting_hr"] == 51
    assert body["yesterday"] == {"steps": 8000, "avg_stress": 31}

    clock.now = datetime(2026, 1, 16, 1, 0)
    previous = ask(new_widget(report_dir))["previous"]
    assert (previous["sleep"], previous["resting_hr"]) == (SLEEP, 51)
    assert not {"yesterday", "recovery_min"} & set(previous)


def test_without_data_the_new_fields_are_null(service):
    body = ask(service)

    assert (body["sleep"], body["resting_hr"]) == (NO_SLEEP, None)
    assert body["yesterday"] == {"steps": None, "avg_stress": None}


def test_a_failed_sleep_part_keeps_its_new_fields(detailed, day, clock):
    day.battery = None  # so that the brief is asked again
    service = new_widget()
    ask(service)
    clock.forward(minutes=30)
    day.score = 75
    day.down(methods=["get_sleep_data"])

    body = ask(service)

    assert (body["readiness"]["score"], body["sleep"], body["resting_hr"]) == (75, SLEEP, 51)


def test_a_failed_yesterday_keeps_its_values_and_nothing_else_suffers(detailed, day, clock):
    day.battery = None
    service = new_widget()
    ask(service)
    clock.forward(minutes=30)
    day.score = 75
    summary_fails_for(day, YESTERDAY)

    body = ask(service)

    assert body["yesterday"] == {"steps": 8000, "avg_stress": 31}
    assert (body["readiness"]["score"], body["stale"]) == (75, False)
    assert body["generated_at"] == clock.now.astimezone().isoformat(timespec="seconds")


def test_a_file_without_the_new_fields_is_read(day, clock, report_dir, caplog):
    """The file of the version deployed before 16.12.2026; its day is not confirmed, so the
    brief is due, here while Garmin is down and then up."""
    old = json.loads(broken_record(readiness={"score": 77, "level": "HIGH"}))
    report = old["records"][TODAY]["report"]
    assert not {"resting_hr", "yesterday"} & set(report)
    old["records"][YESTERDAY] = {
        "report": {**report, "date": YESTERDAY},
        "last_workout": None,
        "listed_at": "2026-01-14T09:00:00+02:00",
    }
    write_records(report_dir, json.dumps(old))
    day.down()
    service = new_widget(report_dir)

    body = ask(service)

    assert (body["readiness"]["score"], body["resting_hr"]) == (77, None)
    assert body["sleep"] == {**NO_SLEEP, "total_min": 430, "score": 82}
    assert body["yesterday"] == {"steps": None, "avg_stress": None}
    assert body["previous"]["resting_hr"] is None
    assert set(stored(report_dir)) == {TODAY, YESTERDAY}
    assert [r for r in caplog.records if r.name == "garmin_mcp.reports"] == []

    day.up()
    clock.forward(minutes=30)
    assert ask(service)["readiness"]["score"] == 80


def test_a_file_without_the_progress_of_the_day_is_not_confirmed(service, day, clock, report_dir):
    """The file of this branch before the confirming brief was added."""
    set_data(day, SYNCED)
    ask(service)
    old = {"records": stored(report_dir)}
    for record in old["records"].values():
        del record["full_at"], record["finished"]
    write_records(report_dir, json.dumps(old))
    clock.now = at(12)

    restarted = new_widget(report_dir)
    assert restarted._store.get(clock.now.date())["finished"] is False
    assert brief_times(calls_at(restarted, day, clock, 10 * 60)) == ["12:00", "14:00"]


@pytest.mark.parametrize("change", [{"full_at": "4242"}, {"finished": None}, {"finished": 1}])
def test_the_progress_of_the_day_is_checked_strictly(clock, report_dir, change):
    data = json.loads(broken_record())
    data["records"][TODAY].update(change)
    write_records(report_dir, json.dumps(data))

    assert reports.ReportStore(report_dir).get(clock.now.date()) is None


@pytest.mark.parametrize(
    "change",
    [
        {"resting_hr": "4242"},
        {"yesterday": None},
        {"yesterday": {"steps": 4242}},
        {"yesterday": {"steps": 1, "avg_stress": True}},
        {"sleep": {"total_min": 430, "score": 82, "deep_min": "4242"}},
        {"sleep": {"total_min": 430}},
        {"sleep": {"total_min": 430, "score": 82, "other": 1}},
    ],
)
def test_the_new_fields_are_checked_strictly(clock, report_dir, change):
    write_records(report_dir, broken_record(**change))

    assert reports.ReportStore(report_dir).get(clock.now.date()) is None


# --- time zone ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("zone", "utc"),
    [
        ("Europe/Kyiv", "2026-01-15T20:30:00+00:00"),
        ("Europe/Kyiv", "2026-07-15T19:30:00+00:00"),
        ("UTC", "2026-01-15T22:30:00+00:00"),
    ],
)
def test_the_evening_list_is_at_2230_local_time(monkeypatch, zone, utc):
    """The container's zone is TZ in deploy/docker/compose.yaml (see test_deploy.py)."""
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        now = datetime.fromisoformat(utc).timestamp()
        record = {"report": {}, "last_workout": None, "listed_at": "2026-01-15T07:00:00+02:00"}
        schedule = Schedule()
        assert schedule.list_wait(now - 60, record) == 60
        assert schedule.list_wait(now, record) == 0
    finally:
        monkeypatch.undo()
        time.tzset()
