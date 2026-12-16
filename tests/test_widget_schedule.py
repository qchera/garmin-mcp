"""When the widget may ask Garmin (D11, 16.12.2026): one successful fetch a day, few calls else.

The rules and the table of the simulated day are in docs/journal/feat-ios-widget.md. Every number
and workout name here is synthetic.
"""

import asyncio
import json
import time
from datetime import datetime, timedelta

import pytest
from test_widget import (
    BRIEF_METHODS,
    CYCLE,
    HOUR,
    OUTAGE,
    RATE_LIMIT,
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


def at(hour, minute=0):
    return datetime(2026, 1, 15, hour, minute)


SYNC = at(8)


def set_data(day, values):
    for name, value in values.items():
        setattr(day, name, value)


def new_widget(directory=None):
    return widget.Widget(CYCLE, reports.ReportStore(directory))


def ask(service):
    """The answer after the refresh this request starts, if one is due."""
    asyncio.run(service.answer())
    settle()
    return asyncio.run(service.answer())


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
        ask(service)
        if new := [call[0] for call in day.garmin.calls[before:]]:
            seen.append((clock.now.strftime("%H:%M"), new))
        clock.forward(minutes=1)
    return seen


# --- the simulated day ----------------------------------------------------------------------


def simulate(day, clock, *, phone=30, sync=SYNC, data=SYNCED, fail=None, workout=None):
    """Minute by minute 00:00-24:00 after a normal day, as the timer and the phone (every
    `phone` minutes, every 15 while there is no verdict) ask."""
    service = new_widget()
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
        set_data(day, data if sync and clock.now >= sync else NOT_SYNCED)
        if clock.now == workout:
            day.activities = [activity("B1", TODAY), *day.activities]
        before = len(day.garmin.calls)
        if phone and clock.now >= request:
            body = asyncio.run(service.answer())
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
        pytest.param({"phone": None}, 10, 1, 2, id="timer-only"),
        pytest.param({}, 10, 1, 2, id="normal"),
        pytest.param({"data": {**SYNCED, "battery": None}}, 20, 3, 2, id="no-body-battery"),
        pytest.param({"data": {**SYNCED, "hrv": None}}, 20, 3, 2, id="no-hrv"),
        pytest.param({"sync": None}, 20, 1, 2, id="watch-not-worn"),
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
def test_after_success_the_day_makes_no_call_until_the_evening(
    service, day, clock, report_dir, restart
):
    set_data(day, SYNCED)
    body = ask(service)
    assert len(day.garmin.calls) == 6  # the probe's sleep answer is reused by the brief
    if restart:
        service = new_widget(report_dir)
    cache.clear()

    assert calls_at(service, day, clock, 15 * 60 + 31) == [("22:30", LIST)]
    later = ask(service)
    assert later == {**body, "trained_today": False}
    assert later["stale"] is False


def test_a_connector_brief_finishes_the_day(service, day, clock, report_dir):
    set_data(day, SYNCED)
    service.record_brief(widget.health.get_daily_brief(TODAY))
    day.garmin.calls.clear()

    assert calls_at(service, day, clock, 120) == [("07:00", LIST)]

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

    assert [time for time, _ in seen] == ["07:00", "07:30", "08:30"]
    assert day.briefs() == 3


def test_a_retry_that_completes_the_report_is_the_last(service, day, clock):
    set_data(day, {**SYNCED, "battery": None})
    ask(service)
    day.battery = 90

    assert [time for time, _ in calls_at(service, day, clock, 15 * 60)] == ["07:30"]
    assert ask(service)["verdict"] == "hard"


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

    assert [time for time, _ in seen] == ["07:00", "07:30", "08:30", "11:30"]
    assert [methods for _, methods in seen[1:]] == [LIST] * 3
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
    for _ in range(100):
        service._schedule.connector_answered(clock.now.timestamp(), done=True)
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
    """The morning's report and list are stored; it is 18:00."""
    set_data(day, SYNCED)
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
    day.down(methods=["get_user_summary"])

    body = ask(service)

    assert body["yesterday"] == {"steps": 8000, "avg_stress": 31}
    assert (body["readiness"]["score"], body["stale"]) == (75, False)
    assert body["generated_at"] == clock.now.astimezone().isoformat(timespec="seconds")


def test_a_file_without_the_new_fields_is_read(day, clock, report_dir, caplog):
    """The file of the version deployed before 16.12.2026; its full report also ends the day."""
    old = json.loads(broken_record(readiness={"score": 77, "level": "HIGH"}))
    report = old["records"][TODAY]["report"]
    assert not {"resting_hr", "yesterday"} & set(report)
    old["records"][YESTERDAY] = {
        "report": {**report, "date": YESTERDAY},
        "last_workout": None,
        "listed_at": "2026-01-14T09:00:00+02:00",
    }
    write_records(report_dir, json.dumps(old))

    body = ask(new_widget(report_dir))

    assert (body["readiness"]["score"], body["resting_hr"]) == (77, None)
    assert body["sleep"] == {**NO_SLEEP, "total_min": 430, "score": 82}
    assert body["yesterday"] == {"steps": None, "avg_stress": None}
    assert body["previous"]["resting_hr"] is None
    assert day.briefs() == 0
    assert set(stored(report_dir)) == {TODAY, YESTERDAY}
    assert [r for r in caplog.records if r.name == "garmin_mcp.reports"] == []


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
