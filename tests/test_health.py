"""Health tools (daily summary, sleep, HRV, body composition) with `auth.call` replaced."""

import json
from datetime import date

import pytest
from conftest import (
    FRESH_TOKENS,
    FakeGarmin,
    assert_no_personal_data,
    call_tool,
    load,
    serve,
    write_token_file,
)
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from garmin_mcp import auth, shaping, tools
from garmin_mcp.tools import InvalidArgument, health

RESPONSES = {
    "get_user_summary": "user_summary.json",
    "get_sleep_data": "sleep_data.json",
    "get_hrv_data": "hrv_data.json",
    "get_body_composition": "body_composition.json",
}


@pytest.fixture
def garmin_calls(monkeypatch):
    """`auth.call` serving the synthetic fixtures; returns the list of recorded calls."""
    return serve(monkeypatch, lambda fn, *args: load(RESPONSES[fn]))


def serve_by_date(monkeypatch, responses_by_date):
    """`auth.call` answering per date (the first argument); returns the recorded calls."""
    return serve(monkeypatch, lambda fn, day, *args: responses_by_date[day])


# --- get_daily_summary -------------------------------------------------------------------


def test_daily_summary_shape_and_units():
    day = shaping.daily_summary(load("user_summary.json"), "2026-01-10")

    assert day == {
        "date": "2026-01-10",
        "steps": 8421,
        "total_kcal": 2510.0,
        "active_kcal": 610.0,
        "bmr_kcal": 1900.0,
        "resting_hr": 55,
        "min_hr": 48,
        "max_hr": 151,
        "avg_stress": 31,
        "max_stress": 92,
        "stress_minutes": {
            "rest": 500.0,
            "low": 240.0,
            "medium": 120.0,
            "high": 60.0,
            "activity": 120.0,
            "uncategorized": 60.0,
        },
        "body_battery_high": 88,
        "body_battery_low": 19,
        "body_battery_at_wake": 84,
        "moderate_intensity_min": 22,
        "vigorous_intensity_min": 14,
    }


@pytest.mark.parametrize("raw", [None, {}])
def test_daily_summary_without_data_is_none_or_nulls(raw):
    assert shaping.daily_summary(raw, "2026-01-11") is None

    day = shaping.daily_summary(raw, "2026-01-11", keep_empty=True)

    assert day["date"] == "2026-01-11"
    assert day["steps"] is None
    assert day["stress_minutes"] == dict.fromkeys(
        ("rest", "low", "medium", "high", "activity", "uncategorized")
    )


def test_daily_summary_negative_stress_means_no_data():
    """Garmin reports -1/-2 as the stress level when there was too little data."""
    raw = {"totalSteps": 100, "averageStressLevel": -1, "maxStressLevel": -2}

    day = shaping.daily_summary(raw, "2026-01-11")

    assert (day["avg_stress"], day["max_stress"]) == (None, None)


def test_get_daily_summary_one_call_per_day(garmin_calls):
    result = health.get_daily_summary("2026-01-09", "2026-01-11")

    assert garmin_calls == [
        ("get_user_summary", ("2026-01-09",), {}),
        ("get_user_summary", ("2026-01-10",), {}),
        ("get_user_summary", ("2026-01-11",), {}),
    ]
    assert result["count"] == 3
    assert [d["date"] for d in result["days"]] == ["2026-01-09", "2026-01-10", "2026-01-11"]


@pytest.mark.parametrize("name", ["get_daily_summary", "get_sleep", "get_hrv"])
def test_daily_tools_end_defaults_to_start_date(garmin_calls, monkeypatch, name):
    """One day per call by default, so an old start_date never trips the 31-day limit."""
    monkeypatch.setattr(tools, "today", lambda: date(2026, 6, 1))

    result = getattr(health, name)("2026-01-10")

    assert [c[1][0] for c in garmin_calls] == ["2026-01-10"]
    assert result["count"] == 1


def test_body_composition_end_defaults_to_today(garmin_calls, monkeypatch):
    monkeypatch.setattr(tools, "today", lambda: date(2026, 1, 31))

    health.get_body_composition("2026-01-01")

    assert garmin_calls[0][1] == ("2026-01-01", "2026-01-31")


def test_get_daily_summary_end_to_end_leaks_no_personal_data(garmin_calls):
    result = call_tool("get_daily_summary", {"start_date": "2026-01-10"})

    assert not result.is_error
    assert_no_personal_data(result, load("user_summary.json"))
    assert "uuid" not in json.dumps(result.structured_content)


# --- get_sleep ---------------------------------------------------------------------------


def test_sleep_night_shape_and_units():
    night = shaping.sleep_night(load("sleep_data.json"), "2026-01-10")

    assert night == {
        "date": "2026-01-10",
        "start_local": "2026-01-09 22:30:00",
        "end_local": "2026-01-10 06:20:00",
        "total_min": 440.0,
        "deep_min": 90.0,
        "light_min": 240.0,
        "rem_min": 110.0,
        "awake_min": 30.0,
        "awake_count": 2,
        "score": 81,
        "score_qualifier": "GOOD",
        "avg_overnight_hrv": 47.0,
        "resting_hr": 54,
        "avg_sleep_stress": 14.0,
        "avg_respiration": 13.0,
    }


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        # A night without sleep: Garmin still answers, with an empty dailySleepDTO.
        {"dailySleepDTO": {"id": None, "userProfilePK": 98765432, "calendarDate": "2026-01-11"}},
    ],
)
def test_sleep_night_without_data_is_none_or_nulls(raw):
    assert shaping.sleep_night(raw, "2026-01-11") is None

    night = shaping.sleep_night(raw, "2026-01-11", keep_empty=True)

    assert night["date"] == "2026-01-11"
    assert set(night) == set(shaping.sleep_night(load("sleep_data.json"), "x"))
    assert all(value is None for key, value in night.items() if key != "date")


def test_get_sleep_keeps_one_entry_per_night_with_nulls(monkeypatch):
    calls = serve_by_date(
        monkeypatch,
        {"2026-01-10": load("sleep_data.json"), "2026-01-11": None},
    )

    result = health.get_sleep("2026-01-10", "2026-01-11")

    assert [c[0] for c in calls] == ["get_sleep_data", "get_sleep_data"]
    assert [n["date"] for n in result["nights"]] == ["2026-01-10", "2026-01-11"]
    assert result["nights"][0]["score"] == 81
    assert result["nights"][1]["score"] is None


def test_get_sleep_end_to_end_leaks_no_personal_data(garmin_calls):
    result = call_tool("get_sleep", {"start_date": "2026-01-10", "end_date": "2026-01-10"})

    assert not result.is_error
    assert_no_personal_data(result, load("sleep_data.json"))
    text = json.dumps(result.structured_content)
    for array in ("sleepLevels", "sleepHeartRate", "sleepMovement", "sleepStress"):
        assert array not in text


# --- get_hrv -----------------------------------------------------------------------------


def test_hrv_night_shape():
    night = shaping.hrv_night(load("hrv_data.json"), "2026-01-10")

    assert night == {
        "date": "2026-01-10",
        "last_night_avg": 47,
        "last_night_5min_high": 71,
        "weekly_avg": 49,
        "status": "BALANCED",
        "baseline_low": 42,
        "baseline_upper": 58,
    }


@pytest.mark.parametrize("raw", [None, {}, {"hrvSummary": None}])
def test_hrv_night_without_data_is_none_or_nulls(raw):
    assert shaping.hrv_night(raw, "2026-01-11") is None

    night = shaping.hrv_night(raw, "2026-01-11", keep_empty=True)

    assert night["date"] == "2026-01-11"
    assert all(value is None for key, value in night.items() if key != "date")


def test_get_hrv_none_from_garmin_gives_null_entry(monkeypatch):
    serve_by_date(monkeypatch, {"2026-01-10": load("hrv_data.json"), "2026-01-11": None})

    result = health.get_hrv("2026-01-10", "2026-01-11")

    assert [n["last_night_avg"] for n in result["nights"]] == [47, None]
    assert result["count"] == 2


def test_get_hrv_end_to_end_leaks_no_personal_data(garmin_calls):
    result = call_tool("get_hrv", {"start_date": "2026-01-10", "end_date": "2026-01-10"})

    assert not result.is_error
    assert_no_personal_data(result, load("hrv_data.json"))
    assert "hrvValue" not in json.dumps(result.structured_content)


# --- get_body_composition ----------------------------------------------------------------


def test_body_composition_grams_to_kg_and_chronological():
    measurements = shaping.body_composition(load("body_composition.json"))

    assert measurements == [
        {
            "date": "2026-01-03",
            "weight_kg": 78.65,
            "bmi": 24.3,
            "body_fat_pct": None,
            "muscle_mass_kg": None,  # Garmin sends 0 when the scale did not measure it
            "bone_mass_kg": None,
            "body_water_pct": None,
            "source": "MANUAL",
        },
        {
            "date": "2026-01-10",
            "weight_kg": 78.45,
            "bmi": 24.2,
            "body_fat_pct": 18.4,
            "muscle_mass_kg": 35.12,
            "bone_mass_kg": 3.21,
            "body_water_pct": 56.2,
            "source": "INDEX_SCALE",
        },
    ]


@pytest.mark.parametrize("raw", [None, {}, {"dateWeightList": None}, {"dateWeightList": []}])
def test_body_composition_without_data_is_empty(raw):
    assert shaping.body_composition(raw) == []


def test_get_body_composition_single_call(garmin_calls):
    result = health.get_body_composition("2025-02-01", "2026-01-31")  # 365 days

    assert garmin_calls == [("get_body_composition", ("2025-02-01", "2026-01-31"), {})]
    assert result["count"] == 2


def test_get_body_composition_end_to_end_has_no_raw_ids(garmin_calls):
    raw = load("body_composition.json")
    result = call_tool("get_body_composition", {"start_date": "2026-01-01"})

    assert not result.is_error
    text = json.dumps(result.structured_content)
    for item in raw["dateWeightList"]:
        assert str(item["samplePk"]) not in text
        assert str(item["timestampGMT"]) not in text
    assert "totalAverage" not in text


# --- date ranges -------------------------------------------------------------------------

DAILY_TOOLS = ["get_daily_summary", "get_sleep", "get_hrv"]


@pytest.mark.parametrize("name", DAILY_TOOLS)
def test_daily_tools_accept_31_days(garmin_calls, name):
    getattr(health, name)("2026-01-01", "2026-01-31")

    assert len(garmin_calls) == 31


@pytest.mark.parametrize("name", DAILY_TOOLS)
def test_daily_tools_reject_32_days(garmin_calls, name):
    with pytest.raises(InvalidArgument, match="31 days"):
        getattr(health, name)("2026-01-01", "2026-02-01")

    assert garmin_calls == []


def test_body_composition_accepts_366_and_rejects_367_days(garmin_calls):
    health.get_body_composition("2025-01-01", "2026-01-01")  # 366 days
    with pytest.raises(InvalidArgument, match="366 days"):
        health.get_body_composition("2025-01-01", "2026-01-02")

    assert len(garmin_calls) == 1


@pytest.mark.parametrize("name", [*DAILY_TOOLS, "get_body_composition"])
@pytest.mark.parametrize(
    ("start", "end", "message"),
    [("2026-1-5", "2026-01-06", "YYYY-MM-DD"), ("2026-01-06", "2026-01-05", "after")],
)
def test_health_tools_reject_bad_dates_as_tool_error(garmin_calls, name, start, end, message):
    with pytest.raises(ToolError, match=message) as caught:
        call_tool(name, {"start_date": start, "end_date": end})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert garmin_calls == []


# --- days Garmin cannot answer -----------------------------------------------------------

# Per tool: its fixture, the list key in the result and a field the fixture fills.
PER_DAY = {
    "get_daily_summary": ("user_summary.json", "days", "steps"),
    "get_sleep": ("sleep_data.json", "nights", "score"),
    "get_hrv": ("hrv_data.json", "nights", "last_night_avg"),
}


def no_data_error():
    """What `auth.call` raises for the library's "No data received from server"."""
    return auth.GarminNoData()


@pytest.mark.parametrize("name", DAILY_TOOLS)
@pytest.mark.parametrize("empty", [None, {}, "raises"])
def test_daily_tools_keep_empty_and_failing_days(monkeypatch, name, empty):
    """One empty and one failing day keep their entries, marked; the call does not fail."""
    fixture, key, field = PER_DAY[name]
    serve_by_date(
        monkeypatch,
        {
            "2026-01-09": load(fixture),
            "2026-01-10": no_data_error() if empty == "raises" else empty,
            "2026-01-11": auth.GarminUnavailable("500 Server Error: Internal Server Error"),
            "2026-01-12": load(fixture),
        },
    )

    result = getattr(health, name)("2026-01-09", "2026-01-12")

    entries = result[key]
    assert result["count"] == 4
    assert [e["date"] for e in entries] == ["2026-01-09", "2026-01-10", "2026-01-11", "2026-01-12"]
    assert [e.get("error") for e in entries] == [None, "no_data", "unavailable", None]
    assert "error" not in entries[0] and "error" not in entries[3]
    assert entries[0][field] is not None
    full_keys = set(entries[0])
    for entry in entries[1:3]:
        assert set(entry) == full_keys | {"error"}
        assert all(
            value is None or value == dict.fromkeys(value)
            for k, value in entry.items()
            if k not in ("date", "error")
        )


def test_night_without_sleep_is_marked_no_data(monkeypatch):
    """Garmin answers a night without sleep with an empty dailySleepDTO, not an error."""
    serve_by_date(monkeypatch, {"2026-01-11": {"dailySleepDTO": {"id": None}}})

    night = health.get_sleep("2026-01-11")["nights"][0]

    assert night["error"] == "no_data"
    assert night["score"] is None


def test_not_found_day_is_marked_no_data(monkeypatch):
    serve_by_date(monkeypatch, {"2026-01-10": auth.GarminNotFound()})

    assert health.get_hrv("2026-01-10")["nights"][0]["error"] == "no_data"


@pytest.mark.parametrize("name", DAILY_TOOLS)
@pytest.mark.parametrize(
    "error",
    [auth.GarminRateLimited("HTTP 429"), auth.GarminAuthRequired("Garmin rejected the tokens.")],
)
def test_rate_limit_or_login_mid_range_aborts_the_call(monkeypatch, name, error):
    fixture = PER_DAY[name][0]
    calls = serve_by_date(
        monkeypatch,
        {"2026-01-09": load(fixture), "2026-01-10": error, "2026-01-11": load(fixture)},
    )

    with pytest.raises(type(error)):
        getattr(health, name)("2026-01-09", "2026-01-11")

    assert len(calls) == 2  # stops at the failing day


def test_marked_days_reach_the_model_end_to_end(monkeypatch):
    serve_by_date(
        monkeypatch,
        {
            "2026-01-10": no_data_error(),
            "2026-01-11": auth.GarminUnavailable("503 Service Unavailable"),
        },
    )

    result = call_tool("get_daily_summary", {"start_date": "2026-01-10", "end_date": "2026-01-11"})

    assert not result.is_error
    days = result.structured_content["days"]
    assert [d["error"] for d in days] == ["no_data", "unavailable"]
    assert "503" not in json.dumps(result.structured_content)


def test_days_after_today_are_no_data_without_calling_garmin(monkeypatch):
    monkeypatch.setattr(tools, "today", lambda: date(2026, 1, 10))
    calls = serve_by_date(
        monkeypatch, {"2026-01-09": load("hrv_data.json"), "2026-01-10": load("hrv_data.json")}
    )

    result = health.get_hrv("2026-01-09", "2026-01-12")

    assert [c[1][0] for c in calls] == ["2026-01-09", "2026-01-10"]
    assert result["count"] == 4
    assert [n.get("error") for n in result["nights"]] == [None, None, "no_data", "no_data"]
    assert result["nights"][3] == {
        **shaping.hrv_night(None, "2026-01-12", keep_empty=True),
        "error": "no_data",
    }


# --- round 1 (/code-review high): library errors through the real `auth.call` -------------
# These use the real `auth.call` and `get_client()` with the FakeGarmin from conftest.

# garminconnect 0.3.22, api/base.py:866-868 (`_require_display_name`).
PROFILE_FAILED = (
    "Could not load the Garmin social profile, so the display name required for this request "
    "is unavailable. Please log in again."
)


@pytest.fixture
def real_call(token_dir):
    """A saved token file, so `auth.call` logs in through FakeGarmin."""
    write_token_file(str(token_dir), FRESH_TOKENS)
    return token_dir


def summary_per_day(monkeypatch, respond):
    """FakeGarmin.get_user_summary answering via `respond(day)`; returns the days asked."""
    asked: list[str] = []

    def get_user_summary(self, day):
        asked.append(day)
        response = respond(day)
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(FakeGarmin, "get_user_summary", get_user_summary, raising=False)
    return asked


def test_r1_login_connection_error_aborts_range_with_one_login(real_call):
    """R1-1: a connection error during login is not a per-day failure: one login, one ToolError."""
    FakeGarmin.login_error = GarminConnectConnectionError("Failed to retrieve social profile: x")

    with pytest.raises(ToolError, match="Could not reach Garmin to log in") as caught:
        call_tool("get_daily_summary", {"start_date": "2026-01-01", "end_date": "2026-01-31"})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert "social profile" not in str(caught.value)  # never Garmin's raw text
    assert FakeGarmin.total_login_calls() == 1


def test_r1_privacy_protected_day_is_no_data_and_keeps_client(real_call, monkeypatch):
    """R1-2: `privacyProtected: true` (the library's bare "Authentication error") is no_data."""
    privacy = GarminConnectAuthenticationError("Authentication error")  # api/health.py:143-144
    asked = summary_per_day(
        monkeypatch, lambda day: privacy if day == "2026-01-10" else load("user_summary.json")
    )

    result = health.get_daily_summary("2026-01-09", "2026-01-11")

    assert asked == ["2026-01-09", "2026-01-10", "2026-01-11"]
    assert [d.get("error") for d in result["days"]] == [None, "no_data", None]
    assert result["days"][2]["steps"] is not None
    assert len(FakeGarmin.instances) == 1  # the client was not dropped


def test_r1_rejected_token_mid_range_still_needs_login(real_call, monkeypatch):
    """R1-2 guard: a real 401 ("Authentication failed: ...") still aborts with login needed."""
    rejected = GarminConnectAuthenticationError("Authentication failed: 401 Unauthorized")
    summary_per_day(monkeypatch, lambda day: rejected)

    with pytest.raises(auth.GarminAuthRequired):
        health.get_daily_summary("2026-01-09", "2026-01-11")


# garminconnect 0.3.22, api/base.py:870-873 (`_require_display_name`).
NO_DISPLAY_NAME = (
    "Display name is not set. Your Garmin profile did not include a display name, so this "
    "request cannot be made."
)


PROFILE_UNAVAILABLE_TEXT = (
    "Garmin could not load your profile, try again in a few minutes; if it keeps failing, "
    "run `uv run garmin-mcp-login`"
)
NO_DISPLAY_NAME_TEXT = "Garmin account has no display name; set one in Garmin Connect"


def profile_failed(cause: BaseException | None) -> GarminConnectConnectionError:
    return chained(GarminConnectConnectionError(PROFILE_FAILED), cause)


def assert_aborts_once_keeping_client(monkeypatch, error, message):
    asked = summary_per_day(monkeypatch, lambda day: error)

    with pytest.raises(ToolError) as caught:
        call_tool("get_daily_summary", {"start_date": "2026-01-01", "end_date": "2026-01-31"})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert str(caught.value).endswith(message)
    assert asked == ["2026-01-01"]  # one abort, not 31 days marked unavailable
    assert len(FakeGarmin.instances) == 1
    assert auth._client is FakeGarmin.instances[0]  # kept: the tokens may well be fine


def chained(outer: BaseException, inner: BaseException) -> BaseException:
    outer.__cause__ = inner
    return outer


# Round 2 (/code-review medium): the profile error is not classified by its cause.
@pytest.mark.parametrize(
    "cause",
    [
        None,
        GarminConnectConnectionError("503 Service Unavailable"),  # R2-a: a 5xx or network error
        GarminConnectTooManyRequestsError("HTTP 427"),  # R2-b: a 427 ...
        # R2-b: ... or a 429 deeper in the chain
        chained(GarminConnectConnectionError("x"), GarminConnectTooManyRequestsError("HTTP 429")),
    ],
    ids=["no-cause", "r2a-503", "r2b-427", "r2b-nested-429"],
)
def test_r2_profile_failure_aborts_once_and_keeps_client(real_call, monkeypatch, cause):
    assert_aborts_once_keeping_client(monkeypatch, profile_failed(cause), PROFILE_UNAVAILABLE_TEXT)


def test_r2_display_name_not_set_aborts_once_and_keeps_client(real_call, monkeypatch):
    assert_aborts_once_keeping_client(
        monkeypatch,
        GarminConnectConnectionError(NO_DISPLAY_NAME),
        NO_DISPLAY_NAME_TEXT,
    )
