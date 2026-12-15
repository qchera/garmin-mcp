"""`GET /widget`, the stored reports and the background refresh (D11), with Garmin faked.

Written before the implementation: the expected results come from the two tables in
docs/journal/feat-ios-widget.md. Every number and workout name here is synthetic.
"""

import asyncio
import json
import logging
import stat
import threading
import time
from datetime import datetime, timedelta

import anyio
import anyio.lowlevel
import pytest
from conftest import FRESH_TOKENS, call_tool, write_token_file
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from garmin_mcp import cache, dates, remote, reports, server, widget

MAIN = "main-synthetic-0123456789-abcdefghijklmnop"
WIDGET = "widget-synthetic-0123456789-abcdefghijklmn"
CYCLE = ("A1", "B1", "A2", "B2")
TODAY = "2026-01-15"
YESTERDAY = "2026-01-14"
RAW_ERROR = "raw garmin text"
MINUTE, HOUR = 60, 3600

RATE_LIMIT = GarminConnectTooManyRequestsError(RAW_ERROR)
OUTAGE = GarminConnectConnectionError(RAW_ERROR)
REJECTED = GarminConnectAuthenticationError(RAW_ERROR)
FAILURES = [
    pytest.param(REJECTED, "login_required", id="login"),
    pytest.param(RATE_LIMIT, "rate_limited", id="rate-limit"),
    pytest.param(OUTAGE, "unavailable", id="unavailable"),
]
BRIEF_METHODS = (
    "get_user_summary",
    "get_sleep_data",
    "get_hrv_data_range",
    "get_training_readiness_range",
)


class Clock:
    """One patched local time behind `dates.today`, the D7 cache and the widget."""

    def __init__(self, monkeypatch):
        self.now = datetime(2026, 1, 15, 9, 30)
        monkeypatch.setattr(dates, "today", lambda: self.now.date())
        monkeypatch.setattr(cache, "_now", lambda: self.now.timestamp())
        monkeypatch.setattr(widget, "_now", lambda: self.now.timestamp())

    def forward(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def activity(name, day, type_key="strength_training", time="18:30:00"):
    return {
        "activityId": 1,
        "activityName": name,
        "activityType": {"typeKey": type_key},
        "startTimeLocal": f"{day} {time}",
    }


class FakeDay:
    """Garmin's answers for any day, changed by tests through the attributes."""

    def __init__(self, recorder):
        self.garmin = recorder
        self.score, self.level, self.recovery = 80, "HIGH", 0
        self.sleep_min, self.hrv, self.battery = 430, 70, 90
        self.activities = [activity("A1", "2026-01-13")]
        self.up()

    def up(self):
        self.garmin.responses.update(
            get_user_summary=lambda day: {"totalSteps": 1, "bodyBatteryAtWakeTime": self.battery},
            get_sleep_data=lambda day: (
                {
                    "dailySleepDTO": {
                        "sleepTimeSeconds": self.sleep_min * 60,
                        "sleepScores": {"overall": {"value": 82}},
                    }
                }
                if self.sleep_min is not None
                else None
            ),
            get_hrv_data_range=lambda first, last: {
                "hrvSummaries": [
                    {
                        "calendarDate": first,
                        "lastNightAvg": self.hrv,
                        "baseline": {"balancedLow": 60, "balancedUpper": 80},
                    }
                ]
                if self.hrv is not None
                else []
            },
            get_training_readiness_range=lambda first, last: (
                [
                    {
                        "calendarDate": first,
                        "score": self.score,
                        "level": self.level,
                        "recoveryTime": self.recovery,
                    }
                ]
                if self.score is not None
                else []
            ),
            get_activities_by_date=lambda *args: self.activities,
        )

    def down(self, error=OUTAGE, methods=(*BRIEF_METHODS, "get_activities_by_date")):
        self.garmin.responses.update(dict.fromkeys(methods, error))

    def briefs(self):
        return self.garmin.count("get_training_readiness_range")

    def lists(self):
        return self.garmin.count("get_activities_by_date")


@pytest.fixture
def day(garmin, token_dir, clock):
    write_token_file(str(token_dir), FRESH_TOKENS)
    return FakeDay(garmin)


@pytest.fixture
def report_dir(tmp_path):
    return tmp_path / "reports"


def make_app(report_dir=None, cycle=CYCLE):
    return remote.build_app(MAIN, remote.WidgetConfig(WIDGET, cycle, report_dir))


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def get(client, path="/widget", token=WIDGET):
    return client.get(path, headers=bearer(token), follow_redirects=False)


@pytest.fixture
def client(day, report_dir):
    """No `with`: the lifespan, hence the background task, does not run."""
    return TestClient(make_app(report_dir))


def ok(client):
    response = get(client)
    assert response.status_code == 200, response.text
    return response.json()


def settle():
    """Wait for the refresh that a request started in the background."""
    for thread in threading.enumerate():
        if thread.name == "garmin-widget-refresh":
            thread.join(5)
            assert not thread.is_alive()


def refreshed(client):
    """The answer after the refresh that this request starts, if one is due."""
    get(client)
    settle()
    return ok(client)


@pytest.fixture(autouse=True)
def no_refresh_outlives_the_test(monkeypatch):
    """Runs before monkeypatch is undone: a late thread must not meet the real Garmin or HOME."""
    yield
    settle()


def stored(report_dir):
    return json.loads((report_dir / reports.FILE_NAME).read_text())["records"]


# --- contract ------------------------------------------------------------------------------


def test_payload_matches_the_contract(client, clock):
    response = get(client)

    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "date": TODAY,
        "generated_at": clock.now.astimezone().isoformat(timespec="seconds"),
        "stale": False,
        "verdict": "hard",
        "reasons": [],
        "readiness": {"score": 80, "level": "HIGH"},
        "recovery_min": 0,
        "sleep": {"total_min": 430, "score": 82},
        "hrv": {"last_night": 70, "low": 60, "high": 80},
        "body_battery": 90,
        "next_workout": "B1",
        "last_workout": {"name": "A1", "date": "2026-01-13"},
        "trained_today": False,
        "previous": None,
    }


def test_activities_are_asked_once_for_30_days_without_the_type_list(client, day):
    ok(client)

    calls = [c for c in day.garmin.calls if c[0] == "get_activities_by_date"]
    assert calls == [("get_activities_by_date", ("2025-12-16", TODAY), {})]
    assert day.garmin.count("get_activity_types") == 0


# --- auth ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, bearer("x" * 43), bearer(MAIN), {"Authorization": f"Basic {WIDGET}"}],
    ids=["missing", "wrong", "main-token", "basic"],
)
def test_widget_without_its_own_token_is_401(client, day, headers):
    response = client.get("/widget", headers=headers)

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert day.garmin.calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/",
        "/widget/",
        "//widget",
        "/widget/../mcp",
        "/widget%2F..%2Fmcp",
        "/widget%2f",
        "/widgets",
        "/Widget",
        "/mcp?path=/widget",
        "/widget;/mcp",
    ],
)
def test_widget_token_opens_nothing_else(client, path):
    assert get(client, path).status_code == 401
    assert client.post(path, headers=bearer(WIDGET), json={}).status_code == 401


def test_widget_route_only_reads(client):
    assert client.post("/widget", headers=bearer(WIDGET)).status_code == 405


@pytest.mark.parametrize("token", [WIDGET, MAIN])
def test_websocket_on_the_widget_path_is_refused(client, token):
    with (
        pytest.raises(WebSocketDisconnect) as caught,
        client.websocket_connect("/widget", headers=bearer(token)),
    ):
        pass
    assert caught.value.code == 1008


def test_health_stays_open_and_main_token_still_passes(client):
    assert client.get("/health").status_code == 200
    assert get(client, "/unknown", MAIN).status_code == 404


def test_without_a_widget_token_the_route_is_off():
    client = TestClient(remote.build_app(MAIN))

    assert get(client, token=MAIN).status_code == 404
    assert client.get("/widget").status_code == 401
    assert get(client).status_code == 401
    assert client.get("/health").status_code == 200


# --- startup -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "cycle", "named"),
    [
        ("w" * 31, "A1,B1", "GARMIN_WIDGET_TOKEN"),
        (MAIN, "A1,B1", "GARMIN_WIDGET_TOKEN"),
        (WIDGET, None, "GARMIN_WIDGET_CYCLE"),
        (WIDGET, " , ,", "GARMIN_WIDGET_CYCLE"),
        (WIDGET, "Secret Plan,B1,secret plan ", "GARMIN_WIDGET_CYCLE"),
    ],
    ids=["short", "same-as-main", "no-cycle", "blank-cycle", "repeated-name"],
)
def test_bad_widget_config_refuses_to_start(monkeypatch, capsys, token, cycle, named):
    monkeypatch.setattr(remote, "_serve", lambda *args: pytest.fail("must not start"))
    monkeypatch.setenv(remote.TOKEN_ENV, MAIN)
    monkeypatch.setenv("GARMIN_WIDGET_TOKEN", token)
    if cycle is not None:
        monkeypatch.setenv("GARMIN_WIDGET_CYCLE", cycle)

    with pytest.raises(SystemExit) as caught:
        remote.run()

    assert caught.value.code == 2
    err = capsys.readouterr().err
    assert named in err
    assert token not in err
    assert "secret plan" not in err.lower()


@pytest.mark.parametrize("value", [None, ""])
def test_no_widget_token_means_no_widget(monkeypatch, value):
    monkeypatch.setenv("GARMIN_WIDGET_CYCLE", "A1")
    if value is not None:
        monkeypatch.setenv("GARMIN_WIDGET_TOKEN", value)

    assert remote.load_widget(MAIN) is None


def test_widget_config_from_env(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("GARMIN_WIDGET_TOKEN", WIDGET)
    monkeypatch.setenv("GARMIN_WIDGET_CYCLE", " A1, B1 ,,A2,B2")
    monkeypatch.setenv("GARMIN_REPORT_DIR", str(tmp_path))

    config = remote.load_widget(MAIN)

    assert (config.token, config.cycle, config.report_dir) == (WIDGET, CYCLE, tmp_path)
    assert WIDGET not in repr(config)
    assert caplog.records == []


def test_without_a_report_dir_one_warning_and_memory_only(monkeypatch, caplog, day, clock):
    monkeypatch.setenv("GARMIN_WIDGET_TOKEN", WIDGET)
    monkeypatch.setenv("GARMIN_WIDGET_CYCLE", "A1,B1")

    client = TestClient(remote.build_app(MAIN, remote.load_widget(MAIN)))
    ok(client)
    clock.forward(hours=4)
    day.down()

    assert refreshed(client)["stale"] is True
    warnings = [r for r in caplog.records if "GARMIN_REPORT_DIR" in r.getMessage()]
    assert len(warnings) == 1


# --- the day's rule ------------------------------------------------------------------------

GOOD = {
    "score": 70,
    "level": "MODERATE",
    "recovery_min": 1440,
    "sleep_min": 360,
    "hrv": 60,
    "hrv_low": 60,
    "body_battery": 60,
}


@pytest.mark.parametrize(
    ("change", "verdict", "reasons"),
    [
        ({}, "hard", []),
        ({"score": 69}, "moderate", ["readiness"]),
        ({"sleep_min": 359}, "moderate", ["sleep"]),
        ({"body_battery": 59}, "moderate", ["body_battery"]),
        ({"hrv": 59}, "moderate", ["hrv"]),
        ({"recovery_min": 1441}, "easy", ["recovery"]),
        ({"score": 40, "level": "LOW"}, "easy", ["readiness"]),
        ({"score": 10, "level": "POOR"}, "easy", ["readiness"]),
        ({"level": "LOW"}, "easy", ["readiness"]),
        (
            {"hrv": 59, "body_battery": 59, "sleep_min": 359},
            "easy",
            ["hrv", "body_battery", "sleep"],
        ),
        ({"hrv": 59, "body_battery": 59}, "moderate", ["hrv", "body_battery"]),
        (
            {"hrv": None, "body_battery": 59, "sleep_min": 359},
            "moderate",
            ["hrv", "body_battery", "sleep"],
        ),
        ({"hrv_low": None}, "moderate", ["hrv"]),
        ({"body_battery": None}, "moderate", ["body_battery"]),
        ({"sleep_min": None}, "moderate", ["sleep"]),
        ({"recovery_min": None}, "hard", []),
        (
            {
                "score": 10,
                "level": "POOR",
                "recovery_min": 2000,
                "sleep_min": 1,
                "hrv": 1,
                "body_battery": 1,
            },
            "easy",
            ["readiness", "hrv", "body_battery", "sleep", "recovery"],
        ),
        ({"score": None, "level": None, "recovery_min": 2000}, None, []),
    ],
)
def test_verdict_rule(change, verdict, reasons):
    assert widget.judge(**{**GOOD, **change}) == (verdict, reasons)


# --- next workout --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("last", "following"), [("A1", "B1"), ("B1", "A2"), ("A2", "B2"), ("B2", "A1")]
)
def test_next_workout_follows_the_cycle(client, day, last, following):
    day.activities = [activity(last, "2026-01-13"), activity("A1", "2026-01-10")]

    body = ok(client)

    assert (body["next_workout"], body["last_workout"]["name"]) == (following, last)


def test_other_names_and_types_are_ignored_and_the_newest_wins(client, day):
    day.activities = [
        activity("B2", "2026-01-15", type_key="running"),
        activity("Stretching", "2026-01-15"),
        activity(None, "2026-01-15"),
        activity("A1", "2026-01-12"),
        activity("  b1 ", "2026-01-14"),
    ]

    body = ok(client)

    assert body["last_workout"] == {"name": "B1", "date": "2026-01-14"}
    assert body["next_workout"] == "A2"
    assert body["trained_today"] is False


def test_trained_today(client, day):
    day.activities = [activity("A2", TODAY, time="08:00:00")]

    assert ok(client)["trained_today"] is True


def test_no_cycle_workout_gives_nulls(client, day):
    day.activities = [activity("Stretching", "2026-01-13")]

    body = ok(client)

    assert (body["next_workout"], body["last_workout"]) == (None, None)
    assert body["trained_today"] is False


# --- freshness -----------------------------------------------------------------------------


def test_full_report_is_reused_for_3_hours_and_workouts_for_10_minutes(client, day, clock):
    first = ok(client)
    clock.forward(minutes=9)
    refreshed(client)
    assert (day.briefs(), day.lists()) == (1, 1)

    clock.forward(minutes=2)
    day.activities = [activity("B1", TODAY, time="09:35:00")]
    body = refreshed(client)
    assert (day.briefs(), day.lists()) == (1, 2)
    assert (body["next_workout"], body["trained_today"]) == ("A2", True)
    assert body["generated_at"] == first["generated_at"]

    clock.forward(hours=2, minutes=48)
    refreshed(client)
    assert day.briefs() == 1
    clock.forward(minutes=1)
    body = refreshed(client)
    assert day.briefs() == 2
    assert body["generated_at"] != first["generated_at"]


def test_full_report_without_body_battery_is_reused_for_30_minutes(client, day, clock):
    """Garmin may have failed only for today's summary: the brief does not say so."""
    day.down(methods=["get_user_summary"])
    assert ok(client)["reasons"] == ["body_battery"]
    day.up()

    clock.forward(minutes=29)
    assert refreshed(client)["body_battery"] is None
    assert day.briefs() == 1

    clock.forward(minutes=1)
    body = refreshed(client)
    assert day.briefs() == 2
    assert (body["body_battery"], body["verdict"]) == (90, "hard")


def test_incomplete_report_does_not_replace_a_full_one_without_body_battery(client, day, clock):
    day.battery = None
    first = ok(client)
    clock.forward(minutes=31)
    day.sleep_min = None

    assert refreshed(client) == first


@pytest.mark.parametrize("missing", ["score", "sleep_min", "hrv"])
def test_incomplete_report_lives_only_in_the_d7_cache(client, day, clock, missing):
    setattr(day, missing, None)
    first = ok(client)
    summaries = day.garmin.count("get_user_summary")

    clock.forward(minutes=9)
    again = refreshed(client)
    assert day.garmin.count("get_user_summary") == summaries
    assert again["generated_at"] == first["generated_at"]

    clock.forward(minutes=2)
    setattr(day, missing, 70)
    assert refreshed(client)["verdict"] is not None
    assert day.garmin.count("get_user_summary") > summaries


def test_no_readiness_score_means_waiting(client, day):
    day.score = None

    body = ok(client)

    assert (body["verdict"], body["reasons"]) == (None, [])
    assert body["readiness"] == {"score": None, "level": None}
    assert body["sleep"]["total_min"] == 430


def test_a_new_day_does_not_reuse_yesterdays_report(client, day, clock):
    clock.now = datetime(2026, 1, 14, 23, 30)
    ok(client)
    clock.now = datetime(2026, 1, 15, 0, 30)
    day.score = 50

    body = ok(client)

    assert day.briefs() == 2
    assert (body["date"], body["readiness"]["score"]) == (TODAY, 50)
    assert body["previous"] == {
        "date": YESTERDAY,
        "verdict": "hard",
        "readiness": {"score": 80, "level": "HIGH"},
        "sleep": {"total_min": 430, "score": 82},
        "hrv": {"last_night": 70, "low": 60, "high": 80},
        "body_battery": 90,
    }


def test_concurrent_requests_ask_garmin_once(day, clock):
    service = widget.Widget(CYCLE, reports.ReportStore(None))
    respond = day.garmin.responses["get_training_readiness_range"]

    def slow(*args):
        time.sleep(0.05)  # long enough for every thread to arrive while the first one fetches
        return respond(*args)

    day.garmin.responses["get_training_readiness_range"] = slow
    answers = []
    threads = [
        threading.Thread(target=lambda: answers.append(asyncio.run(service.answer())))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(answers) == 8
    assert (day.briefs(), day.lists()) == (1, 1)


# --- Garmin fails --------------------------------------------------------------------------


@pytest.mark.parametrize(("error", "code"), FAILURES)
def test_failure_with_a_report_of_today_is_stale(client, day, clock, error, code):
    first = ok(client)
    clock.forward(hours=4)
    day.down(error)

    assert refreshed(client) == {**first, "stale": True}


@pytest.mark.parametrize(("error", "code"), FAILURES)
def test_failure_without_any_report_is_503(client, day, caplog, error, code):
    caplog.set_level(logging.DEBUG, logger="garmin_mcp.widget")
    day.down(error)

    response = get(client)

    assert response.status_code == 503
    assert response.json() == {"error": code}
    assert response.headers["cache-control"] == "no-store"
    own = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.widget"]
    assert all(RAW_ERROR not in text and WIDGET not in text for text in own)


def test_missing_garmin_tokens_is_login_required(garmin, token_dir, clock):
    response = get(TestClient(make_app()))

    assert (response.status_code, response.json()) == (503, {"error": "login_required"})


@pytest.mark.parametrize("method", BRIEF_METHODS[1:])
def test_an_unavailable_part_does_not_replace_todays_report(client, day, clock, method):
    """get_daily_brief marks such a part `unavailable` instead of raising."""
    first = ok(client)
    clock.forward(hours=4)
    day.down(methods=[method])

    assert refreshed(client) == {**first, "stale": True}


def test_a_lost_body_battery_keeps_the_morning_value(client, day, clock):
    ok(client)
    clock.forward(hours=4)
    day.down(methods=["get_user_summary"])

    body = refreshed(client)

    assert (body["body_battery"], body["verdict"], body["stale"]) == (90, "hard", False)


def test_one_unavailable_part_still_gives_the_rest(client, day):
    day.down(methods=["get_sleep_data"])

    body = ok(client)

    assert body["sleep"] == {"total_min": None, "score": None}
    assert (body["verdict"], body["reasons"], body["stale"]) == ("moderate", ["sleep"], False)


@pytest.mark.parametrize(("error", "code"), FAILURES)
def test_only_the_workout_list_fails(client, day, error, code):
    day.down(error, methods=["get_activities_by_date"])

    body = ok(client)

    assert (body["verdict"], body["stale"]) == ("hard", False)
    assert (body["next_workout"], body["last_workout"]) == (None, None)
    assert body["trained_today"] is None
    assert ok(client) == body  # the same once the report comes from the store


def test_stale_answer_without_a_known_workout(client, day, clock):
    day.down(methods=["get_activities_by_date"])
    ok(client)
    clock.forward(hours=4)
    day.down()

    body = refreshed(client)

    assert (body["stale"], body["next_workout"], body["trained_today"]) == (True, None, None)


def test_workout_list_fails_next_to_a_stored_report(client, day, clock):
    """No brief was asked for, so Garmin as a whole did not answer: the stored answer, stale."""
    first = ok(client)
    clock.forward(minutes=30)
    day.down()

    assert refreshed(client) == {**first, "stale": True}


def test_only_yesterdays_report_is_stored(client, day, clock):
    clock.now = datetime(2026, 1, 14, 22, 0)
    ok(client)
    clock.now = datetime(2026, 1, 15, 8, 0)
    day.down()

    body = ok(client)

    assert (body["date"], body["stale"], body["verdict"]) == (TODAY, True, None)
    assert body["generated_at"] is None
    assert body["reasons"] == []
    assert body["readiness"] == {"score": None, "level": None}
    assert body["previous"]["date"] == YESTERDAY
    assert body["next_workout"] == "B1"


# --- stored reports ------------------------------------------------------------------------


def test_file_keeps_only_today_and_yesterday(client, clock, report_dir):
    for number in (13, 14, 15):
        clock.now = datetime(2026, 1, number, 9, 0)
        ok(client)

    assert sorted(stored(report_dir)) == [YESTERDAY, TODAY]
    assert stat.S_IMODE((report_dir / reports.FILE_NAME).stat().st_mode) == 0o600
    assert [p.name for p in report_dir.iterdir()] == [reports.FILE_NAME]


def test_old_records_are_not_served(client, day, clock, report_dir):
    ok(client)
    clock.forward(days=2)
    day.down()

    assert get(client).status_code == 503
    assert get(TestClient(make_app(report_dir))).status_code == 503


def test_restart_while_garmin_is_down_serves_the_stored_report(client, day, clock, report_dir):
    first = ok(client)
    clock.forward(hours=4)
    day.down()

    assert refreshed(TestClient(make_app(report_dir))) == {**first, "stale": True}


def test_restart_does_not_ask_for_a_fresh_full_report_again(client, day, clock, report_dir):
    first = ok(client)
    clock.forward(hours=1)

    assert refreshed(TestClient(make_app(report_dir))) == first
    assert day.briefs() == 1


def test_incomplete_report_does_not_replace_a_full_one(client, day, clock, report_dir):
    first = ok(client)
    clock.forward(hours=4)
    day.sleep_min = None

    body = refreshed(client)

    assert body == first  # Garmin did answer, so not stale
    assert stored(report_dir)[TODAY]["report"]["sleep"]["total_min"] == 430


def write_records(report_dir, text):
    report_dir.mkdir(exist_ok=True)
    (report_dir / reports.FILE_NAME).write_text(text)


def broken_record(**changes):
    report = {
        "date": TODAY,
        "generated_at": "2026-01-15T09:00:00+02:00",
        "verdict": "hard",
        "reasons": [],
        "readiness": {"score": 4242, "level": "HIGH"},
        "recovery_min": 0,
        "sleep": {"total_min": 430, "score": 82},
        "hrv": {"last_night": 70, "low": 60, "high": 80},
        "body_battery": 90,
        **changes,
    }
    return json.dumps({"records": {TODAY: {"report": report, "last_workout": None}}})


@pytest.mark.parametrize(
    "text",
    [
        "{4242",
        "[]",
        '{"records": [4242]}',
        '{"records": {"2026-01-15": null}}',
        broken_record(sleep=4242),
        broken_record(generated_at="4242"),
        broken_record(generated_at="2026-01-15T09:00:00"),
        broken_record(body_battery="4242"),
    ],
)
def test_damaged_file_is_ignored_and_replaced(day, report_dir, caplog, text):
    write_records(report_dir, text)

    client = TestClient(make_app(report_dir))

    assert ok(client)["readiness"]["score"] == 80
    assert stored(report_dir)[TODAY]["report"]["readiness"]["score"] == 80
    own = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.reports"]
    assert own
    assert all("4242" not in message for message in own)


def test_unwritable_directory_keeps_the_server_working(day, clock, tmp_path, caplog):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a directory")
    client = TestClient(make_app(blocked))

    first = ok(client)
    clock.forward(hours=4)
    day.down()

    assert refreshed(client) == {**first, "stale": True}  # from memory
    own = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.reports"]
    assert own
    assert all("430" not in text and "hard" not in text for text in own)


def test_failed_replace_keeps_the_old_file_and_no_leftovers(client, clock, report_dir, monkeypatch):
    ok(client)
    before = stored(report_dir)

    def fail(*args):
        raise PermissionError("no")

    monkeypatch.setattr(reports.os, "replace", fail)
    clock.forward(hours=4)
    refreshed(client)

    assert stored(report_dir) == before
    assert [p.name for p in report_dir.iterdir()] == [reports.FILE_NAME]


# --- get_daily_brief through the connector -------------------------------------------------


def connector_brief(client, arguments):
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_daily_brief", "arguments": arguments},
    }
    headers = {
        **bearer(MAIN),
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    response = client.post("/mcp", json=message, headers=headers)
    assert response.status_code == 200
    return response.json()["result"]


@pytest.fixture
def idle(monkeypatch):
    """The app's lifespan without a background refresh."""

    async def nothing(service):
        await anyio.sleep_forever()

    monkeypatch.setattr(widget, "keep_fresh", nothing)


def test_connector_brief_stores_todays_report(day, clock, report_dir, idle):
    with TestClient(make_app(report_dir)) as client:
        result = connector_brief(client, {})

        assert result["isError"] is False
        assert result["structuredContent"] == call_tool("get_daily_brief", {}).structured_content
        assert stored(report_dir)[TODAY]["report"]["verdict"] == "hard"
        assert (day.briefs(), day.lists()) == (1, 0)

        clock.forward(minutes=30)
        assert refreshed(client)["next_workout"] == "B1"
        assert (day.briefs(), day.lists()) == (1, 1)

        # A later connector call refreshes the report and keeps the known workout.
        clock.forward(minutes=30)
        day.score = 75
        connector_brief(client, {"date": TODAY})
    assert stored(report_dir)[TODAY]["report"]["readiness"]["score"] == 75
    assert stored(report_dir)[TODAY]["last_workout"]["name"] == "A1"


@pytest.mark.parametrize("asked", ["2026-01-05", YESTERDAY])
def test_connector_brief_for_another_day_stores_nothing(day, report_dir, idle, asked):
    with TestClient(make_app(report_dir)) as client:
        assert connector_brief(client, {"date": asked})["isError"] is False

    assert not report_dir.exists()


def test_a_storing_failure_does_not_reach_the_tool(day, report_dir, idle, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("score 80")

    monkeypatch.setattr(reports.ReportStore, "update", fail)
    with TestClient(make_app(report_dir)) as client:
        result = connector_brief(client, {})

    assert result["isError"] is False
    assert result["structuredContent"]["training_readiness"]["score"] == 80
    own = [r.getMessage() for r in caplog.records if r.name == "garmin_mcp.server"]
    assert any("RuntimeError" in text for text in own)
    assert all("score 80" not in text for text in own)


def test_mcp_tools_are_unchanged_by_the_widget():
    def listed(mcp_server):
        return {t.name: t.model_dump() for t in asyncio.run(mcp_server.list_tools())}

    plain = listed(server.build_server(remote=True))
    hooked = listed(server.build_server(remote=True, on_daily_brief=lambda brief: None))

    assert len(plain) == 10
    assert hooked == plain
    assert len(listed(server.mcp)) == 11


def test_stdio_stores_nothing(day, report_dir, monkeypatch):
    monkeypatch.setenv("GARMIN_WIDGET_TOKEN", WIDGET)
    monkeypatch.setenv("GARMIN_WIDGET_CYCLE", "A1")
    monkeypatch.setenv("GARMIN_REPORT_DIR", str(report_dir))
    monkeypatch.setattr(widget, "keep_fresh", lambda *a: pytest.fail("no background task"))
    monkeypatch.setattr(server.mcp, "run", lambda transport: None)

    server.main([])
    call_tool("get_daily_brief", {})

    assert not report_dir.exists()


# --- background refresh --------------------------------------------------------------------


class Stop(Exception):
    pass


def run_loop(service, clock, steps):
    """`keep_fresh` with a sleep that moves the clock; returns the first `steps` delays."""
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        clock.forward(seconds=seconds)
        if len(delays) == steps:
            raise Stop

    with pytest.raises(Stop):
        asyncio.run(widget.keep_fresh(service, sleep))
    return delays


@pytest.fixture
def service(day, report_dir):
    return widget.Widget(CYCLE, reports.ReportStore(report_dir))


def test_background_full_report_every_3_hours(service, day, clock, report_dir):
    assert run_loop(service, clock, 3) == [3 * HOUR] * 3
    assert day.briefs() == 3
    assert stored(report_dir)[TODAY]["last_workout"] == {"name": "A1", "date": "2026-01-13"}


def test_background_incomplete_report_every_30_minutes(service, day, clock):
    day.score = None

    assert run_loop(service, clock, 3) == [30 * MINUTE] * 3


@pytest.mark.parametrize(
    ("error", "delay"),
    [(REJECTED, HOUR), (RATE_LIMIT, HOUR), (OUTAGE, 30 * MINUTE)],
    ids=["login", "rate-limit", "unavailable"],
)
def test_background_failure_backs_off_and_goes_on(service, day, clock, error, delay):
    day.down(error)
    assert run_loop(service, clock, 2) == [delay] * 2

    day.up()
    assert run_loop(service, clock, 1) == [3 * HOUR]


def test_background_sleeps_at_night(service, day, clock):
    clock.now = datetime(2026, 1, 15, 3, 0)
    assert run_loop(service, clock, 1) == [4 * HOUR]
    assert day.garmin.calls == []

    clock.now = datetime(2026, 1, 15, 22, 0)
    assert run_loop(service, clock, 1) == [9 * HOUR]
    assert day.briefs() == 1
    assert clock.now == datetime(2026, 1, 16, 7, 0)


def test_background_full_report_without_body_battery_every_30_minutes(service, day, clock):
    day.battery = None

    assert run_loop(service, clock, 2) == [30 * MINUTE] * 2
    assert day.briefs() == 2

    day.battery = 90
    assert run_loop(service, clock, 1) == [3 * HOUR]


def test_background_failure_without_body_battery_is_retried_in_30_minutes(service, day, clock):
    day.battery = None
    asyncio.run(service.answer())
    clock.forward(minutes=30)
    day.down()

    assert run_loop(service, clock, 1) == [30 * MINUTE]


def test_background_waits_out_a_report_stored_by_someone_else(service, day, clock):
    asyncio.run(service.answer())
    clock.forward(hours=1)

    assert run_loop(service, clock, 1) == [2 * HOUR]
    assert day.briefs() == 1


def test_background_survives_an_unexpected_error(service, clock, monkeypatch, caplog):
    def fail():
        raise RuntimeError(RAW_ERROR)

    monkeypatch.setattr(service, "refresh", fail)

    assert run_loop(service, clock, 2) == [30 * MINUTE] * 2
    own = [r for r in caplog.records if r.name == "garmin_mcp.widget"]
    assert [r.getMessage().count("RuntimeError") for r in own] == [1, 1]
    assert all(RAW_ERROR not in r.getMessage() and not r.exc_info for r in own)


def test_background_task_lives_with_the_app(day, report_dir, monkeypatch):
    """It starts and stops with the lifespan, and the MCP session manager still runs."""
    events = []
    started = threading.Event()

    async def task(service):
        events.append("start")
        started.set()
        try:
            await anyio.sleep_forever()
        finally:
            events.append("stop")

    monkeypatch.setattr(widget, "keep_fresh", task)
    with TestClient(make_app(report_dir)) as client:
        assert started.wait(5)
        assert events == ["start"]
        assert connector_brief(client, {})["isError"] is False
    assert events == ["start", "stop"]


def test_background_task_does_not_start_without_the_widget(monkeypatch):
    monkeypatch.setattr(widget, "keep_fresh", lambda *a: pytest.fail("no background task"))

    with TestClient(remote.build_app(MAIN)) as client:
        assert client.get("/health").status_code == 200


# --- review round 1: the stored answer first, Garmin in the background ---------------------


class Gate:
    """Garmin that hangs: every answer of `method` waits until `open()`."""

    def __init__(self, day, method="get_user_summary"):
        self.entered, self._opened = threading.Event(), threading.Event()
        respond = day.garmin.responses[method]

        def hang(*args):
            self.entered.set()
            assert self._opened.wait(30)
            return respond(*args) if callable(respond) else respond

        day.garmin.responses[method] = hang

    def open(self):
        self._opened.set()


@pytest.fixture
def hang(day):
    """Calling it makes Garmin hang; everything is let go when the test ends."""
    gates = []

    def start(*args):
        gates.append(Gate(day, *args))
        return gates[-1]

    yield start
    for gate in gates:
        gate.open()


def promptly(call):
    """`call()`'s result, failing instead of blocking when it waits for Garmin."""
    results = []
    thread = threading.Thread(target=lambda: results.append(call()))
    thread.start()
    thread.join(3)
    assert results, "the answer waits for Garmin"
    return results[0]


def test_stored_report_is_served_at_once_while_garmin_hangs(client, day, clock, hang):
    first = ok(client)
    clock.forward(hours=4)
    day.score = 75
    gate = hang()

    assert promptly(lambda: ok(client)) == first  # a running refresh is not a failure
    assert gate.entered.wait(5)
    assert promptly(lambda: ok(client)) == first

    gate.open()
    settle()
    body = ok(client)
    assert (body["readiness"]["score"], body["stale"]) == (75, False)
    assert body["generated_at"] == clock.now.astimezone().isoformat(timespec="seconds")


def test_one_refresh_at_a_time_shared_with_the_background_task(service, day, clock, hang):
    asyncio.run(service.answer())
    clock.forward(hours=4)
    gate = hang()
    before = day.garmin.count("get_user_summary")

    async def scenario():
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(widget.keep_fresh, service)
            for _ in range(20):
                await service.answer()
                await anyio.lowlevel.checkpoint()
            tasks.cancel_scope.cancel()

    asyncio.run(scenario())
    assert gate.entered.wait(5)
    assert day.garmin.count("get_user_summary") == before + 1
    running = [t for t in threading.enumerate() if t.name == "garmin-widget-refresh"]
    assert len(running) == 1


@pytest.mark.parametrize("yesterday", [False, True])
def test_nothing_stored_for_today_waits_only_until_the_deadline(
    client, day, clock, hang, monkeypatch, yesterday
):
    if yesterday:
        clock.now = datetime(2026, 1, 14, 22, 0)
        ok(client)
        clock.now = datetime(2026, 1, 15, 8, 0)
    monkeypatch.setattr(widget, "ANSWER_SECONDS", 0.05, raising=False)
    gate = hang()

    response = promptly(lambda: get(client))

    if yesterday:
        body = response.json()
        assert (body["stale"], body["verdict"], body["generated_at"]) == (True, None, None)
        assert (body["previous"]["date"], body["next_workout"]) == (YESTERDAY, "B1")
    else:
        assert (response.status_code, response.json()) == (503, {"error": "unavailable"})

    gate.open()
    settle()
    briefs = day.briefs()
    body = ok(client)
    assert (body["verdict"], body["stale"], day.briefs()) == ("hard", False, briefs)


def test_the_deadline_is_below_the_scripts_timeout():
    assert 5 <= widget.ANSWER_SECONDS < 15


def test_waiting_requests_leave_the_mcp_thread_pool_alone(day, report_dir, hang):
    gate = hang()
    app = make_app(report_dir)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/widget",
        "raw_path": b"/widget",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {WIDGET}".encode())],
    }
    statuses = []

    async def request():
        async def receive():
            await anyio.sleep_forever()

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        await app(dict(scope), receive, send)

    async def scenario():
        async with anyio.create_task_group() as tasks:
            for _ in range(50):
                tasks.start_soon(request)
            while not gate.entered.is_set():
                await anyio.sleep(0.01)
            borrowed = anyio.to_thread.current_default_thread_limiter().borrowed_tokens
            gate.open()
        return borrowed

    assert asyncio.run(scenario()) == 0
    assert statuses == [200] * 50
    assert day.briefs() == 1


def test_a_hung_call_does_not_hold_up_the_shutdown(day, report_dir, hang):
    """The app stops, and no thread is left that the interpreter would wait for at exit."""
    gate = hang()
    before = set(threading.enumerate())
    app = make_app(report_dir)

    async def live():
        async def receive():
            if not started:
                started.append(True)
                return {"type": "lifespan.startup"}
            while not gate.entered.is_set():
                await anyio.sleep(0.01)
            return {"type": "lifespan.shutdown"}

        async def send(message):
            sent.append(message["type"])

        started, sent = [], []
        await app({"type": "lifespan", "state": {}}, receive, send)
        return sent

    sent = promptly(lambda: asyncio.run(live()))
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert [t.name for t in threading.enumerate() if t not in before and not t.daemon] == []


# --- review round 1: merging, back-off, unknown values --------------------------------------


def test_a_new_score_is_taken_though_another_part_failed(client, day, clock):
    day.score = None
    assert ok(client)["verdict"] is None
    clock.forward(minutes=31)
    day.score = 80
    day.down(methods=["get_hrv_data_range"])

    body = refreshed(client)

    assert (body["readiness"]["score"], body["hrv"]["last_night"]) == (80, 70)
    assert (body["verdict"], body["reasons"], body["stale"]) == ("hard", [], False)


@pytest.mark.parametrize(
    ("method", "kept"),
    [
        ("get_sleep_data", {"sleep": {"total_min": 430, "score": 82}}),
        ("get_hrv_data_range", {"hrv": {"last_night": 70, "low": 60, "high": 80}}),
        (
            "get_training_readiness_range",
            {"readiness": {"score": 80, "level": "HIGH"}, "recovery_min": 0},
        ),
    ],
)
def test_a_failed_part_keeps_its_stored_values_as_a_whole(client, day, clock, method, kept):
    ok(client)
    clock.forward(hours=4)
    day.score, day.level, day.recovery = 40, "LOW", 2000
    day.sleep_min, day.hrv = 300, 50
    day.down(methods=[method])
    new = {
        "readiness": {"score": 40, "level": "LOW"},
        "recovery_min": 2000,
        "sleep": {"total_min": 300, "score": 82},
        "hrv": {"last_night": 50, "low": 60, "high": 80},
    }

    body = refreshed(client)

    assert {field: body[field] for field in new} == {**new, **kept}
    assert body["stale"] is False
    assert body["verdict"] == ("moderate" if "readiness" in kept else "easy")


def test_a_merge_never_makes_a_full_report_incomplete(client, day, clock):
    first = ok(client)
    clock.forward(hours=4)
    day.score, day.sleep_min = 75, None
    day.down(methods=["get_hrv_data_range"])

    body = refreshed(client)

    assert {**body, "stale": False} == first


def test_every_part_failed_is_a_failure(client, day, clock):
    first = ok(client)
    clock.forward(hours=4)
    day.down(methods=BRIEF_METHODS[1:])

    assert refreshed(client) == {**first, "stale": True}


@pytest.mark.parametrize(("error", "code"), FAILURES)
def test_new_brief_without_the_list_keeps_the_stored_workout(client, day, clock, error, code):
    ok(client)
    clock.forward(hours=4)
    day.score = 75
    day.down(error, methods=["get_activities_by_date"])

    body = refreshed(client)

    assert (body["readiness"]["score"], body["stale"]) == (75, False)
    assert body["last_workout"] == {"name": "A1", "date": "2026-01-13"}
    assert body["next_workout"] == "B1"


@pytest.mark.parametrize(
    ("error", "code"), [(REJECTED, "login_required"), (RATE_LIMIT, "rate_limited")]
)
def test_back_off_covers_widget_requests(client, day, clock, error, code):
    day.down(error)
    assert get(client).json() == {"error": code}
    day.up()
    calls = len(day.garmin.calls)

    clock.forward(minutes=59)
    response = get(client)
    settle()
    assert (response.status_code, response.json()) == (503, {"error": code})
    assert len(day.garmin.calls) == calls

    clock.forward(minutes=1)
    assert ok(client)["verdict"] == "hard"


def test_back_off_serves_the_stored_report_without_garmin(client, day, clock):
    first = ok(client)
    clock.forward(hours=4)
    day.down(RATE_LIMIT)
    refreshed(client)
    calls = len(day.garmin.calls)

    clock.forward(minutes=30)
    assert refreshed(client) == {**first, "stale": True}
    assert len(day.garmin.calls) == calls


def test_back_off_after_a_widget_request_covers_the_background_task(service, day, clock):
    day.down(RATE_LIMIT)
    with pytest.raises(widget.Unavailable):
        asyncio.run(service.answer())
    calls = len(day.garmin.calls)

    clock.forward(minutes=20)
    assert run_loop(service, clock, 1) == [40 * MINUTE]
    assert len(day.garmin.calls) == calls


@pytest.mark.parametrize(
    ("error", "status"), [(REJECTED, 200), (RATE_LIMIT, 503)], ids=["login", "rate-limit"]
)
def test_new_tokens_end_only_a_login_back_off(client, day, clock, token_dir, error, status):
    day.down(error)
    assert get(client).status_code == 503
    day.up()
    clock.forward(minutes=5)
    assert get(client).status_code == 503

    write_token_file(str(token_dir), '{"di_token": "newer"}')

    assert get(client).status_code == status


def test_new_tokens_end_a_back_off_for_missing_ones(garmin, token_dir, clock):
    day = FakeDay(garmin)
    client = TestClient(make_app())
    assert get(client).json() == {"error": "login_required"}
    assert get(client).json() == {"error": "login_required"}

    write_token_file(str(token_dir), FRESH_TOKENS)

    assert ok(client)["verdict"] == "hard"
    assert day.briefs() == 1


@pytest.mark.parametrize("error", [REJECTED, RATE_LIMIT], ids=["login", "rate-limit"])
def test_connector_brief_ends_a_back_off(day, clock, report_dir, idle, error):
    with TestClient(make_app(report_dir)) as client:
        day.down(error)
        assert get(client).status_code == 503
        day.up()
        clock.forward(minutes=5)
        assert get(client).status_code == 503

        connector_brief(client, {})

        body = refreshed(client)
        assert (body["stale"], body["next_workout"]) == (False, "B1")


def test_connector_brief_out_of_the_cache_does_not_end_a_back_off(day, clock, report_dir, idle):
    """It did not reach Garmin, so it says nothing about the rate limit."""
    with TestClient(make_app(report_dir)) as client:
        day.down(RATE_LIMIT, methods=["get_activities_by_date"])
        ok(client)
        day.up()
        clock.forward(minutes=5)

        connector_brief(client, {})

        refreshed(client)
        assert (day.briefs(), day.lists()) == (1, 1)


@pytest.mark.parametrize("broken", ["get_daily_brief", "list_activities"])
def test_unexpected_error_serves_the_stored_report(client, day, clock, monkeypatch, caplog, broken):
    def fail(*args, **kwargs):
        raise RuntimeError(RAW_ERROR)

    first = ok(client)
    clock.forward(minutes=30 if broken == "list_activities" else 240)
    owner = widget.health if broken == "get_daily_brief" else widget.activities
    monkeypatch.setattr(owner, broken, fail)

    assert refreshed(client) == {**first, "stale": True}
    own = [r for r in caplog.records if r.name == "garmin_mcp.widget"]
    assert any("RuntimeError" in r.getMessage() for r in own)
    assert all(RAW_ERROR not in r.getMessage() and not r.exc_info for r in own)


def test_unexpected_error_without_a_report_is_503(client, monkeypatch):
    def fail(*args):
        raise RuntimeError(RAW_ERROR)

    monkeypatch.setattr(widget.health, "get_daily_brief", fail)

    response = get(client)

    assert (response.status_code, response.json()) == (503, {"error": "unavailable"})


def test_background_outage_with_an_expired_full_report_is_retried_in_30_minutes(
    service, day, clock
):
    assert run_loop(service, clock, 1) == [3 * HOUR]
    day.down()

    assert run_loop(service, clock, 2) == [30 * MINUTE] * 2


def test_trained_today_is_unknown_without_todays_list(client, day, clock):
    clock.now = datetime(2026, 1, 14, 22, 0)
    ok(client)
    clock.now = datetime(2026, 1, 15, 8, 0)
    day.down(methods=["get_activities_by_date"])

    body = ok(client)

    assert (body["verdict"], body["next_workout"], body["trained_today"]) == ("hard", "B1", None)


def test_no_workout_in_todays_list_is_known_after_a_restart(client, day, report_dir):
    day.activities = []
    ok(client)
    day.down()

    body = ok(TestClient(make_app(report_dir)))

    assert (body["last_workout"], body["trained_today"]) == (None, False)


@pytest.mark.parametrize(("trained_on", "expected"), [(TODAY, True), ("2026-01-13", None)])
def test_a_file_without_the_list_time_is_still_read(day, report_dir, caplog, trained_on, expected):
    """The shape written before the list time was added."""
    old = json.loads(broken_record(readiness={"score": 77, "level": "HIGH"}))
    old["records"][TODAY]["last_workout"] = {"name": "A1", "date": trained_on}
    write_records(report_dir, json.dumps(old))
    day.down()

    body = refreshed(TestClient(make_app(report_dir)))

    assert (body["readiness"]["score"], body["next_workout"]) == (77, "B1")
    assert body["trained_today"] is expected
    assert [r for r in caplog.records if r.name == "garmin_mcp.reports"] == []


# --- review round 2 ------------------------------------------------------------------------


def test_unreadable_token_directory_does_not_stop_later_refreshes(client, day, clock, token_dir):
    ok(client)
    clock.forward(hours=4)
    day.score = 75
    token_dir.chmod(0)
    try:
        assert refreshed(client)["stale"] is True
    finally:
        token_dir.chmod(0o700)

    body = refreshed(client)

    assert (body["readiness"]["score"], body["stale"]) == (75, False)


def test_unreadable_token_directory_during_a_login_back_off_is_not_a_500(
    client, day, clock, token_dir
):
    first = ok(client)
    clock.forward(hours=4)
    day.down(REJECTED)
    refreshed(client)
    token_dir.chmod(0)
    try:
        assert refreshed(client) == {**first, "stale": True}
    finally:
        token_dir.chmod(0o700)


def test_a_refresh_always_ends(service, day, monkeypatch):
    """Even when the bookkeeping after the Garmin calls fails."""

    def fail():
        raise RuntimeError(RAW_ERROR)

    day.down(REJECTED)
    with monkeypatch.context() as patch:
        patch.setattr(widget.auth, "token_stamp", fail)
        refresh = service.start_refresh()
        settle()
    assert refresh.done()

    day.up()
    assert asyncio.run(service.answer())["verdict"] == "hard"


def test_a_thread_that_cannot_start_leaves_the_stored_report(
    service, day, clock, monkeypatch, caplog
):
    first = asyncio.run(service.answer())
    clock.forward(hours=4)
    day.score = 75
    start = threading.Thread.start

    def fail(thread):
        if thread.name == widget.REFRESH_THREAD:
            raise RuntimeError(RAW_ERROR)
        start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail)
        assert asyncio.run(service.answer()) == first
    own = [r for r in caplog.records if r.name == "garmin_mcp.widget"]
    assert [r.getMessage().count("RuntimeError") for r in own] == [1]
    assert all(RAW_ERROR not in r.getMessage() and not r.exc_info for r in own)

    asyncio.run(service.answer())
    settle()
    assert asyncio.run(service.answer())["readiness"]["score"] == 75


@pytest.fixture
def empty_morning(client, day, clock):
    """Stored after midnight, before the watch synced: a report without a single value."""
    synced = (day.score, day.sleep_min, day.hrv, day.battery)
    clock.now = datetime(2026, 1, 15, 0, 1)
    day.score = day.sleep_min = day.hrv = day.battery = None
    assert ok(client)["verdict"] is None
    clock.now = datetime(2026, 1, 15, 8, 0)
    day.score, day.sleep_min, day.hrv, day.battery = synced


def test_an_empty_report_waits_for_the_first_data(client, empty_morning):
    body = ok(client)

    assert (body["verdict"], body["stale"], body["next_workout"]) == ("hard", False, "B1")


def test_an_empty_report_waits_only_until_the_deadline(client, empty_morning, hang, monkeypatch):
    monkeypatch.setattr(widget, "ANSWER_SECONDS", 0.05)
    gate = hang()

    body = promptly(lambda: ok(client))

    assert (body["verdict"], body["next_workout"]) == (None, "B1")
    # A refresh that is already running is waited for as well.
    monkeypatch.setattr(widget, "ANSWER_SECONDS", 5)
    assert gate.entered.wait(5)
    threading.Timer(0.1, gate.open).start()
    assert ok(client)["verdict"] == "hard"


def test_a_token_file_rewritten_by_the_library_does_not_end_a_login_back_off(
    client, day, clock, token_dir
):
    """On a 401 garminconnect refreshes and saves the tokens, retries, and only then raises."""
    ok(client)
    clock.forward(hours=4)
    rejected = []

    def reject(*args):
        rejected.append(args)
        write_token_file(str(token_dir), json.dumps({"di_token": f"rotated-{len(rejected)}"}))
        return REJECTED

    day.garmin.responses["get_user_summary"] = reject
    for _ in range(4):
        refreshed(client)
        clock.forward(minutes=10)

    assert len(rejected) == 1


@pytest.mark.parametrize("error", [REJECTED, RATE_LIMIT], ids=["login", "rate-limit"])
def test_an_older_refresh_does_not_undo_a_connector_brief(
    day, clock, report_dir, idle, hang, error
):
    with TestClient(make_app(report_dir)) as client:
        ok(client)
        clock.forward(hours=4)
        day.down(error)
        gate = hang()
        get(client)
        assert gate.entered.wait(5)
        day.up()
        day.score = 75
        connector_brief(client, {})
        lists = day.lists()

        gate.open()
        settle()

        body = ok(client)
        assert (body["readiness"]["score"], body["stale"]) == (75, False)
        settle()
        assert day.lists() == lists + 1  # no back-off: the due workout list is asked for


def test_a_failure_after_a_connector_brief_still_counts(day, clock, report_dir, idle):
    """Only a refresh that was running during the brief is ignored."""
    with TestClient(make_app(report_dir)) as client:
        connector_brief(client, {})
        clock.forward(hours=4)
        day.down(RATE_LIMIT)

        assert refreshed(client)["stale"] is True
        calls = len(day.garmin.calls)
        clock.forward(minutes=30)
        refreshed(client)
        assert len(day.garmin.calls) == calls


def test_a_report_with_a_kept_part_stays_due(client, day, clock):
    first = ok(client)
    clock.forward(hours=4)
    day.sleep_min = 440
    day.down(methods=["get_training_readiness_range"])

    body = refreshed(client)
    assert (body["sleep"]["total_min"], body["readiness"]["score"]) == (440, 80)
    assert (body["generated_at"], body["stale"]) == (first["generated_at"], False)

    day.up()
    day.score, day.level = 40, "LOW"
    clock.forward(minutes=30)
    body = refreshed(client)
    assert (body["readiness"]["score"], body["verdict"]) == (40, "easy")
    assert body["generated_at"] == clock.now.astimezone().isoformat(timespec="seconds")


def test_a_kept_part_is_retried_by_the_timer_every_30_minutes(service, day, clock):
    assert run_loop(service, clock, 1) == [3 * HOUR]
    day.sleep_min = 440
    day.down(methods=["get_training_readiness_range"])

    assert run_loop(service, clock, 3) == [30 * MINUTE] * 3

    day.up()
    assert run_loop(service, clock, 1) == [3 * HOUR]


def test_a_missing_body_battery_is_not_a_failed_part(client, day, clock):
    ok(client)
    clock.forward(hours=4)
    day.score, day.battery = 75, None

    body = refreshed(client)

    assert (body["readiness"]["score"], body["body_battery"]) == (75, 90)
    assert body["generated_at"] == clock.now.astimezone().isoformat(timespec="seconds")
