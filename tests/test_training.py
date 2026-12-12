"""Training readiness, training status and the daily brief (D10), with Garmin faked.

Written before the implementation: the expected results come from the table in
docs/journal/feat-training-readiness.md; the fixtures are synthetic, in the key sets verified
live on 12.12.2026.
"""

import asyncio
import copy
import json
from datetime import date

import pytest
from conftest import (
    FRESH_TOKENS,
    assert_no_personal_data,
    call_tool,
    load,
    serve,
    write_token_file,
)
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from garmin_mcp import auth, dates, server, shaping
from garmin_mcp.tools import InvalidArgument, health

DEVICE_IDS = ("1234567890", "1234567891")

FACTORS = ("sleep_score", "sleep_history", "recovery_time", "hrv", "acute_load", "stress_history")

READINESS_0111 = {
    "date": "2026-01-11",
    "computed_at": "2026-01-11T11:26:00.0",
    "score": 62,
    "level": "MODERATE",
    "feedback_short": "RECOVERING_AND_INCREASING",
    "feedback_long": "MOD_RT_MOD_SS_GOOD",
    "sleep_score": 81,
    "recovery_time_min": 627,
    "recovery_time_change": "NO_CHANGE_SLEEP",
    "acute_load": 412,
    "hrv_weekly_avg": 50,
    "valid_sleep": True,
    "factors": {
        "sleep_score": {"percent": 80, "feedback": "GOOD"},
        "sleep_history": {"percent": 65, "feedback": "MODERATE"},
        "recovery_time": {"percent": 55, "feedback": "MODERATE"},
        "hrv": {"percent": 70, "feedback": "GOOD"},
        "acute_load": {"percent": 90, "feedback": "VERY_GOOD"},
        "stress_history": {"percent": 75, "feedback": "GOOD"},
    },
}

NULL_FACTORS = {name: {"percent": None, "feedback": None} for name in FACTORS}


def null_readiness(day, error):
    """The all-null readiness entry with its D6 marker."""
    entry = dict.fromkeys(READINESS_0111)
    return {**entry, "date": day, "factors": NULL_FACTORS, "error": error}


def readiness_entries():
    return load("training_readiness_range.json")


def readiness_entry(day):
    """A copy of the fixture's entry for `day`."""
    return copy.deepcopy(next(e for e in readiness_entries() if e["calendarDate"] == day))


def assert_no_device_ids(value):
    text = json.dumps(value)
    for device_id in DEVICE_IDS:
        assert device_id not in text


# --- shaping.training_readiness -----------------------------------------------------------


def test_training_readiness_shape():
    assert shaping.training_readiness(readiness_entry("2026-01-11"), "2026-01-11") == READINESS_0111


@pytest.mark.parametrize("raw", [None, {}])
def test_training_readiness_without_data_is_none_or_nulls(raw):
    assert shaping.training_readiness(raw, "2026-01-10") is None

    entry = shaping.training_readiness(raw, "2026-01-10", keep_empty=True)

    assert entry == {k: v for k, v in null_readiness("2026-01-10", None).items() if k != "error"}


# --- get_training_readiness ---------------------------------------------------------------


@pytest.fixture
def readiness_calls(monkeypatch):
    return serve(monkeypatch, lambda fn, *args: readiness_entries())


def test_get_training_readiness_one_range_call_entry_per_day_in_order(readiness_calls):
    """Garmin's entries come in any order; a day missing from them is no_data."""
    result = health.get_training_readiness("2026-01-09", "2026-01-11")

    assert readiness_calls == [("get_training_readiness_range", ("2026-01-09", "2026-01-11"), {})]
    assert result["count"] == 3
    assert [d["date"] for d in result["days"]] == ["2026-01-09", "2026-01-10", "2026-01-11"]
    assert result["days"][0]["score"] == 81
    assert "error" not in result["days"][0]
    assert result["days"][1] == null_readiness("2026-01-10", "no_data")
    assert result["days"][2] == READINESS_0111


def test_get_training_readiness_seven_days_one_call(readiness_calls):
    result = health.get_training_readiness("2026-01-05", "2026-01-11")

    assert len(readiness_calls) == 1
    assert result["count"] == 7


def test_get_training_readiness_end_defaults_to_start(readiness_calls, monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 6, 1))

    result = health.get_training_readiness("2026-01-11")

    assert readiness_calls == [("get_training_readiness_range", ("2026-01-11", "2026-01-11"), {})]
    assert result == {"count": 1, "days": [READINESS_0111]}


def test_get_training_readiness_accepts_31_and_rejects_32_days(readiness_calls):
    assert health.get_training_readiness("2026-01-01", "2026-01-31")["count"] == 31
    with pytest.raises(InvalidArgument, match="31 days"):
        health.get_training_readiness("2026-01-01", "2026-02-01")

    assert len(readiness_calls) == 1


def entries_for_0110(*variants):
    """Several recalculations of 2026-01-10: (timestampLocal, inputContext, score) each."""
    entries = []
    for local, context, score in variants:
        entry = readiness_entry("2026-01-11")
        entry.update(
            calendarDate="2026-01-10", timestampLocal=local, inputContext=context, score=score
        )
        entries.append(entry)
    return entries


def test_get_training_readiness_prefers_the_after_wakeup_entry(monkeypatch):
    serve(
        monkeypatch,
        entries_for_0110(
            ("2026-01-10T11:26:00.0", None, 50),
            ("2026-01-10T06:40:00.0", "AFTER_WAKEUP_RESET", 70),
            ("2026-01-10T18:05:00.0", "UPDATE_REALTIME_VARIABLES", 40),
        ),
    )

    day = health.get_training_readiness("2026-01-10")["days"][0]

    assert (day["score"], day["computed_at"]) == (70, "2026-01-10T06:40:00.0")


def test_get_training_readiness_without_wakeup_entry_takes_the_newest(monkeypatch):
    serve(
        monkeypatch,
        entries_for_0110(
            ("2026-01-10T11:26:00.0", None, 50),
            ("2026-01-10T18:05:00.0", None, 40),
            ("2026-01-10T06:40:00.0", None, 70),
        ),
    )

    day = health.get_training_readiness("2026-01-10")["days"][0]

    assert (day["score"], day["computed_at"]) == (40, "2026-01-10T18:05:00.0")


@pytest.mark.parametrize(
    "answer",
    [None, [], {"calendarDate": "2026-01-10", "score": 70}, auth.GarminNotFound()],
    ids=["none", "empty-list", "non-list", "not-found"],
)
def test_get_training_readiness_empty_answer_gives_no_data_for_every_day(monkeypatch, answer):
    serve(monkeypatch, answer)

    result = health.get_training_readiness("2026-01-09", "2026-01-11")

    assert result["days"] == [
        null_readiness(day, "no_data") for day in ("2026-01-09", "2026-01-10", "2026-01-11")
    ]


def test_get_training_readiness_unavailable_marks_every_requested_day(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 10))
    calls = serve(monkeypatch, auth.GarminUnavailable("503 Service Unavailable"))

    result = health.get_training_readiness("2026-01-09", "2026-01-11")

    assert calls == [("get_training_readiness_range", ("2026-01-09", "2026-01-10"), {})]
    assert [d["error"] for d in result["days"]] == ["unavailable", "unavailable", "no_data"]


def test_get_training_readiness_asks_only_up_to_today(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 10))
    calls = serve(monkeypatch, readiness_entries())

    result = health.get_training_readiness("2026-01-09", "2026-01-12")

    assert calls == [("get_training_readiness_range", ("2026-01-09", "2026-01-10"), {})]
    # 01-11 is in Garmin's answer but after today: never asked for, so no_data.
    assert [d.get("error") for d in result["days"]] == [None, "no_data", "no_data", "no_data"]


def test_get_training_readiness_future_range_makes_no_call(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 8))
    calls = serve(monkeypatch, readiness_entries())

    result = health.get_training_readiness("2026-01-09", "2026-01-10")

    assert calls == []
    assert result == {
        "count": 2,
        "days": [null_readiness("2026-01-09", "no_data"), null_readiness("2026-01-10", "no_data")],
    }


@pytest.mark.parametrize(
    "error",
    [
        auth.GarminRateLimited("HTTP 429"),
        auth.GarminAuthRequired("Garmin rejected the tokens."),
        auth.GarminLoginFailed("x"),
        auth.GarminProfileUnavailable(),
    ],
    ids=["rate-limit", "auth", "login", "profile"],
)
def test_get_training_readiness_abort_errors_propagate(monkeypatch, error):
    serve(monkeypatch, error)

    with pytest.raises(type(error)):
        health.get_training_readiness("2026-01-09", "2026-01-11")


def test_get_training_readiness_end_to_end_leaks_no_personal_data(readiness_calls):
    result = call_tool(
        "get_training_readiness", {"start_date": "2026-01-09", "end_date": "2026-01-11"}
    )

    assert not result.is_error
    assert_no_personal_data(result, readiness_entries())
    assert_no_device_ids(result.structured_content)
    for text in (json.dumps(result.structured_content), *(c.text for c in result.content)):
        for raw_only in ("deviceId", "primaryActivityTracker", "inputContext"):
            assert raw_only not in text


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [("2026-1-5", "2026-01-06", "YYYY-MM-DD"), ("2026-01-06", "2026-01-05", "after")],
)
def test_get_training_readiness_rejects_bad_dates_as_tool_error(
    readiness_calls, start, end, message
):
    with pytest.raises(ToolError, match=message) as caught:
        call_tool("get_training_readiness", {"start_date": start, "end_date": end})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert readiness_calls == []


# --- shaping.training_status --------------------------------------------------------------

STATUS_0110 = {
    "date": "2026-01-10",
    "status_date": "2026-01-10",
    "status_code": 7,
    "status": "PRODUCTIVE_3",
    "since": "2026-01-02",
    "paused": False,
    "fitness_trend": 2,
    "load": {
        "acute": 420,
        "chronic": 380,
        "chronic_min": 300.5,
        "chronic_max": 460.5,
        "acwr": 1.1,
        "acwr_percent": 55,
        "acwr_status": "OPTIMAL",
    },
    "load_balance": {
        "date": "2026-01-10",
        "aerobic_low": {"load": 612.5, "target_min": 400, "target_max": 700},
        "aerobic_high": {"load": 210.5, "target_min": 300, "target_max": 600},
        "anaerobic": {"load": 95.5, "target_min": 100, "target_max": 300},
        "feedback": "AEROBIC_HIGH_SHORTAGE",
    },
    "vo2max": {"value": 49.0, "precise": 48.6, "date": "2026-01-08"},
}

NULL_LOAD = dict.fromkeys(STATUS_0110["load"])
NULL_TARGET = {"load": None, "target_min": None, "target_max": None}
NULL_BALANCE = {
    "date": None,
    "aerobic_low": NULL_TARGET,
    "aerobic_high": NULL_TARGET,
    "anaerobic": NULL_TARGET,
    "feedback": None,
}
NULL_VO2MAX = {"value": None, "precise": None, "date": None}


def null_status(day, error=None):
    entry = {
        **dict.fromkeys(STATUS_0110),
        "date": day,
        "load": NULL_LOAD,
        "load_balance": NULL_BALANCE,
        "vo2max": NULL_VO2MAX,
    }
    return entry if error is None else {**entry, "error": error}


def status_raw():
    return load("training_status.json")


def test_training_status_shape_takes_the_primary_device():
    """The primary device's entries come second in both maps, so this is not "the first"."""
    assert shaping.training_status(status_raw(), "2026-01-10") == STATUS_0110


def test_training_status_keeps_the_dates_garmin_computed_each_part():
    """`mostRecent*` is the latest record as of the asked day: after a week without a sync it
    is older than `date`, so each part says when Garmin computed it (PR #1 review)."""
    raw = status_raw()
    primary = DEVICE_IDS[0]
    raw["mostRecentTrainingStatus"]["latestTrainingStatusData"][primary]["calendarDate"] = (
        "2026-01-08"
    )
    raw["mostRecentTrainingLoadBalance"]["metricsTrainingLoadBalanceDTOMap"][primary][
        "calendarDate"
    ] = "2026-01-06"

    status = shaping.training_status(raw, "2026-01-15")

    assert status["date"] == "2026-01-15"
    assert status["status_date"] == "2026-01-08"
    assert status["load_balance"]["date"] == "2026-01-06"
    assert status["vo2max"]["date"] == "2026-01-08"


def test_training_status_without_primary_flag_takes_the_first_entry():
    raw = status_raw()
    for path in (
        ("mostRecentTrainingStatus", "latestTrainingStatusData"),
        ("mostRecentTrainingLoadBalance", "metricsTrainingLoadBalanceDTOMap"),
    ):
        device_map = raw[path[0]][path[1]]
        for item in device_map.values():
            item.pop("primaryTrainingDevice")

    status = shaping.training_status(raw, "2026-01-10")

    assert status["status"] == "SECONDARY_DEVICE"
    assert status["paused"] is True
    assert status["load"]["acute"] == 1
    assert status["load_balance"]["feedback"] == "SECONDARY_DEVICE"


def test_training_status_missing_parts_give_nulls():
    raw = status_raw()
    raw["mostRecentVO2Max"]["generic"] = None
    raw["mostRecentTrainingLoadBalance"]["metricsTrainingLoadBalanceDTOMap"] = {}

    status = shaping.training_status(raw, "2026-01-10")

    assert status["vo2max"] == NULL_VO2MAX
    assert status["load_balance"] == NULL_BALANCE
    assert status["status"] == "PRODUCTIVE_3"
    assert status["load"] == STATUS_0110["load"]


def test_training_status_without_acute_load_dto_gives_null_load():
    raw = status_raw()
    for item in raw["mostRecentTrainingStatus"]["latestTrainingStatusData"].values():
        item["acuteTrainingLoadDTO"] = None

    status = shaping.training_status(raw, "2026-01-10")

    assert status["load"] == NULL_LOAD
    assert status["status_code"] == 7


def test_training_status_only_vo2max_is_still_data():
    raw = status_raw()
    raw["mostRecentTrainingStatus"] = None
    raw["mostRecentTrainingLoadBalance"] = None

    status = shaping.training_status(raw, "2026-01-10")

    assert status == {**null_status("2026-01-10"), "vo2max": STATUS_0110["vo2max"]}


# Answers without any training status: nothing, or only the user id and empty parts.
EMPTY_STATUS_ANSWERS = [
    None,
    {},
    {
        "userId": 98765435,
        "mostRecentVO2Max": None,
        "mostRecentTrainingLoadBalance": None,
        "mostRecentTrainingStatus": None,
        "heatAltitudeAcclimationDTO": None,
    },
    {
        "userId": 98765435,
        "mostRecentVO2Max": {"userId": 98765435, "generic": None, "cycling": None},
        "mostRecentTrainingLoadBalance": {
            "userId": 98765435,
            "metricsTrainingLoadBalanceDTOMap": {},
            "recordedDevices": [],
        },
        "mostRecentTrainingStatus": {
            "userId": 98765435,
            "latestTrainingStatusData": {},
            "recordedDevices": [],
        },
    },
]
EMPTY_STATUS_IDS = ["none", "empty", "null-parts", "empty-maps"]


@pytest.mark.parametrize("raw", EMPTY_STATUS_ANSWERS, ids=EMPTY_STATUS_IDS)
def test_training_status_without_data_is_none_or_nulls(raw):
    assert shaping.training_status(raw, "2026-01-10") is None
    assert shaping.training_status(raw, "2026-01-10", keep_empty=True) == null_status("2026-01-10")


# --- get_training_status ------------------------------------------------------------------


def test_get_training_status_one_call(monkeypatch):
    calls = serve(monkeypatch, status_raw())

    result = health.get_training_status("2026-01-10")

    assert calls == [("get_training_status", ("2026-01-10",), {})]
    assert result == STATUS_0110


@pytest.mark.parametrize(
    "answer",
    [*EMPTY_STATUS_ANSWERS, auth.GarminNotFound(), auth.GarminNoData()],
    ids=[*EMPTY_STATUS_IDS, "not-found", "no-data"],
)
def test_get_training_status_without_data_is_marked_no_data(monkeypatch, answer):
    """D6 for one day: all fields null plus "error": "no_data", not a failed call."""
    serve(monkeypatch, answer)

    assert health.get_training_status("2026-01-10") == null_status("2026-01-10", "no_data")


def test_get_training_status_unavailable_is_marked(monkeypatch):
    serve(monkeypatch, auth.GarminUnavailable("503 Service Unavailable"))

    assert health.get_training_status("2026-01-10") == null_status("2026-01-10", "unavailable")


def test_get_training_status_future_date_is_no_data_without_a_call(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 9))
    calls = serve(monkeypatch, status_raw())

    assert health.get_training_status("2026-01-10") == null_status("2026-01-10", "no_data")
    assert calls == []


@pytest.mark.parametrize(
    "error",
    [auth.GarminRateLimited("HTTP 429"), auth.GarminAuthRequired("Garmin rejected the tokens.")],
    ids=["rate-limit", "auth"],
)
def test_get_training_status_abort_errors_propagate(monkeypatch, error):
    serve(monkeypatch, error)

    with pytest.raises(type(error)):
        health.get_training_status("2026-01-10")


def test_get_training_status_rejects_a_bad_date_as_tool_error(monkeypatch):
    calls = serve(monkeypatch, status_raw())

    with pytest.raises(ToolError, match="YYYY-MM-DD") as caught:
        call_tool("get_training_status", {"date": "10.01.2026"})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert calls == []


def test_get_training_status_end_to_end_leaks_no_ids(monkeypatch):
    serve(monkeypatch, status_raw())

    result = call_tool("get_training_status", {"date": "2026-01-10"})

    assert not result.is_error
    assert result.structured_content == STATUS_0110
    for text in (json.dumps(result.structured_content), *(c.text for c in result.content)):
        for raw_only in (*DEVICE_IDS, "98765435", "deviceName", "imageURL", "userId"):
            assert raw_only not in text


# --- get_daily_brief ----------------------------------------------------------------------

BRIEF_DAY = "2026-01-11"
BRIEF_YESTERDAY = "2026-01-10"


def summary_with_wake(value):
    raw = load("user_summary.json")
    raw["bodyBatteryAtWakeTime"] = value
    return raw


def brief_answers(fn, *args):
    """Synthetic answers for every call the brief makes; the two daily summaries differ."""
    if fn == "get_user_summary":
        return summary_with_wake({BRIEF_YESTERDAY: 70, BRIEF_DAY: 84}[args[0]])
    return {
        "get_sleep_data": load("sleep_data.json"),
        "get_hrv_data_range": load("hrv_data_range.json"),
        "get_training_readiness_range": readiness_entries(),
    }[fn]


def brief_answers_with(**overrides):
    """`brief_answers`, with `overrides[fn]` (a value, an exception or `(day) -> answer`)."""

    def respond(fn, *args):
        if fn in overrides:
            override = overrides[fn]
            return override(args[0]) if callable(override) else override
        return brief_answers(fn, *args)

    return respond


@pytest.fixture
def past_today(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 20))


BRIEF_CALLS = sorted(
    [
        ("get_sleep_data", (BRIEF_DAY,), {}),
        ("get_hrv_data_range", (BRIEF_DAY, BRIEF_DAY), {}),
        ("get_training_readiness_range", (BRIEF_DAY, BRIEF_DAY), {}),
        ("get_user_summary", (BRIEF_YESTERDAY,), {}),
        ("get_user_summary", (BRIEF_DAY,), {}),
    ]
)


def brief(day=None):
    """The brief as the model gets it (structured content of the tool call)."""
    result = call_tool("get_daily_brief", {} if day is None else {"date": day})
    assert not result.is_error
    return result.structured_content


def test_get_daily_brief_reuses_the_entry_shapes_of_the_single_tools(monkeypatch, past_today):
    serve(monkeypatch, brief_answers)

    result = brief(BRIEF_DAY)

    assert result == {
        "date": BRIEF_DAY,
        "sleep": health.get_sleep(BRIEF_DAY)["nights"][0],
        "hrv": health.get_hrv(BRIEF_DAY)["nights"][0],
        "training_readiness": health.get_training_readiness(BRIEF_DAY)["days"][0],
        "yesterday": health.get_daily_summary(BRIEF_YESTERDAY)["days"][0],
        "body_battery_at_wake": 84,
    }
    assert result["sleep"]["score"] == 81
    assert result["hrv"]["last_night_avg"] == 52
    assert result["training_readiness"] == READINESS_0111
    assert result["yesterday"]["date"] == BRIEF_YESTERDAY
    assert result["yesterday"]["body_battery_at_wake"] == 70  # yesterday's, not today's


def test_get_daily_brief_makes_one_call_per_part(monkeypatch, past_today):
    calls = serve(monkeypatch, brief_answers)

    brief(BRIEF_DAY)

    assert sorted(calls) == BRIEF_CALLS


def test_get_daily_brief_date_defaults_to_today(monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 11))
    calls = serve(monkeypatch, brief_answers)

    result = brief()

    assert result["date"] == BRIEF_DAY
    assert sorted(calls) == BRIEF_CALLS


def test_get_daily_brief_schema_has_an_optional_date():
    schema = {t.name: t.input_schema for t in asyncio.run(server.mcp.list_tools())}[
        "get_daily_brief"
    ]
    assert set(schema["properties"]) == {"date"}
    assert "date" not in schema.get("required", [])


def test_get_daily_brief_failed_parts_carry_their_error(monkeypatch, past_today):
    serve(
        monkeypatch,
        brief_answers_with(
            get_sleep_data=auth.GarminUnavailable("503 Service Unavailable"),
            get_training_readiness_range=[],
        ),
    )

    result = brief(BRIEF_DAY)

    assert result["sleep"] == {
        **shaping.sleep_night(None, BRIEF_DAY, keep_empty=True),
        "error": "unavailable",
    }
    assert result["training_readiness"] == null_readiness(BRIEF_DAY, "no_data")
    assert "error" not in result["hrv"]
    assert result["hrv"]["last_night_avg"] == 52
    assert "error" not in result["yesterday"]
    assert result["body_battery_at_wake"] == 84
    assert "503" not in json.dumps(result)


def test_get_daily_brief_yesterday_unavailable_keeps_wake_value(monkeypatch, past_today):
    serve(
        monkeypatch,
        brief_answers_with(
            get_user_summary=lambda day: (
                auth.GarminUnavailable("500") if day == BRIEF_YESTERDAY else summary_with_wake(84)
            )
        ),
    )

    result = brief(BRIEF_DAY)

    assert result["yesterday"] == {
        **shaping.daily_summary(None, BRIEF_YESTERDAY, keep_empty=True),
        "error": "unavailable",
    }
    assert result["body_battery_at_wake"] == 84


@pytest.mark.parametrize(
    "answer",
    [auth.GarminUnavailable("500"), auth.GarminNoData(), None],
    ids=["unavailable", "no-data", "empty"],
)
def test_get_daily_brief_without_todays_summary_has_null_wake_value(
    monkeypatch, past_today, answer
):
    serve(
        monkeypatch,
        brief_answers_with(
            get_user_summary=lambda day: answer if day == BRIEF_DAY else summary_with_wake(70)
        ),
    )

    result = brief(BRIEF_DAY)

    assert result["body_battery_at_wake"] is None
    assert result["yesterday"]["body_battery_at_wake"] == 70
    assert "error" not in result["yesterday"]


def test_get_daily_brief_every_part_failing_still_answers(monkeypatch, past_today):
    serve(monkeypatch, auth.GarminUnavailable("503 Service Unavailable"))

    result = brief(BRIEF_DAY)

    for part in ("sleep", "hrv", "training_readiness", "yesterday"):
        assert result[part]["error"] == "unavailable", part
    assert result["body_battery_at_wake"] is None


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (auth.GarminRateLimited("HTTP 429"), "rate limit"),
        (auth.GarminAuthRequired("Garmin rejected the tokens."), "garmin-mcp-login"),
    ],
    ids=["rate-limit", "auth"],
)
def test_get_daily_brief_abort_errors_fail_the_call(monkeypatch, past_today, error, message):
    serve(monkeypatch, brief_answers_with(get_hrv_data_range=error))

    with pytest.raises(ToolError, match=message) as caught:
        call_tool("get_daily_brief", {"date": BRIEF_DAY})

    assert not isinstance(caught.value, UnexpectedToolError)


def test_get_daily_brief_rejects_a_bad_date_as_tool_error(monkeypatch):
    calls = serve(monkeypatch, brief_answers)

    with pytest.raises(ToolError, match="YYYY-MM-DD") as caught:
        call_tool("get_daily_brief", {"date": "2026-1-11"})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert calls == []


def test_get_daily_brief_end_to_end_leaks_no_personal_data(monkeypatch, past_today):
    serve(monkeypatch, brief_answers)

    result = call_tool("get_daily_brief", {"date": BRIEF_DAY})

    assert not result.is_error
    assert_no_personal_data(
        result,
        load("sleep_data.json"),
        load("hrv_data_range.json"),
        readiness_entries(),
        load("user_summary.json"),
    )
    assert_no_device_ids(result.structured_content)


# --- the brief and the response cache (D7), through the real `auth.call` ------------------


@pytest.fixture
def real_garmin(token_dir, garmin, past_today):
    """A saved token file and FakeGarmin answering the brief's methods with the fixtures."""
    write_token_file(str(token_dir), FRESH_TOKENS)
    garmin.responses.update(
        get_sleep_data=lambda day: load("sleep_data.json"),
        get_hrv_data_range=lambda first, last: load("hrv_data_range.json"),
        get_training_readiness_range=lambda first, last: readiness_entries(),
        get_user_summary=lambda day: summary_with_wake({BRIEF_YESTERDAY: 70, BRIEF_DAY: 84}[day]),
        get_training_status=lambda day: status_raw(),
    )
    return garmin


def test_repeated_brief_makes_no_garmin_calls(real_garmin):
    first = brief(BRIEF_DAY)
    asked = len(real_garmin.calls)

    second = brief(BRIEF_DAY)

    assert asked == 5
    assert len(real_garmin.calls) == asked
    assert second == first


def test_brief_after_the_single_tools_makes_no_garmin_calls(real_garmin):
    health.get_sleep(BRIEF_DAY)
    health.get_hrv(BRIEF_DAY)
    health.get_training_readiness(BRIEF_DAY)
    health.get_daily_summary(BRIEF_YESTERDAY, BRIEF_DAY)
    asked = len(real_garmin.calls)

    brief(BRIEF_DAY)

    assert asked == 5
    assert len(real_garmin.calls) == asked


def test_brief_for_today_is_cached_too(real_garmin, monkeypatch):
    """Today's answers are kept for 10 minutes (D7): a repeat within them asks nothing."""
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 11))

    brief()
    asked = len(real_garmin.calls)
    brief()

    assert asked == 5
    assert len(real_garmin.calls) == asked


def test_repeated_training_readiness_and_status_are_cached(real_garmin):
    health.get_training_readiness("2026-01-09", "2026-01-11")
    health.get_training_readiness("2026-01-09", "2026-01-11")
    health.get_training_status("2026-01-10")
    health.get_training_status("2026-01-10")

    assert real_garmin.count("get_training_readiness_range") == 1
    assert real_garmin.count("get_training_status") == 1
