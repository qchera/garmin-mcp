"""Activity tools, with `auth.call` replaced by a recorder serving synthetic fixtures."""

from datetime import date

import pytest
from conftest import (
    FRESH_TOKENS,
    FakeGarmin,
    assert_no_personal_data,
    call_tool,
    load,
    write_token_file,
)
from garminconnect import GarminConnectConnectionError
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from garmin_mcp import auth, cache, dates, shaping
from garmin_mcp.tools import InvalidArgument, activities


@pytest.fixture
def garmin_calls(monkeypatch):
    """Replace `auth.call` with canned responses; returns the list of recorded calls."""
    calls: list[tuple] = []
    responses = {
        "get_activities_by_date": load("activities_by_date.json"),
        "get_activity": load("activity_strength.json"),
        "get_activity_exercise_sets": load("exercise_sets.json"),
        "get_activity_types": load("activity_types.json"),
    }

    def fake_call(fn, /, *args, **kwargs):
        calls.append((fn, args, kwargs))
        return responses[fn]

    monkeypatch.setattr(auth, "call", fake_call)
    return calls


def test_list_activities_passes_dates_without_type(garmin_calls):
    result = activities.list_activities("2026-01-01", "2026-01-31", activity_type="running")

    # The type is never sent: Garmin answers 400 for sub types such as strength_training.
    assert garmin_calls == [
        ("get_activity_types", (), {"cache": auth.STABLE}),
        ("get_activities_by_date", ("2026-01-01", "2026-01-31"), {}),
    ]
    assert [a["id"] for a in result["activities"]] == [1000000001]


def test_list_activities_filters_strength_client_side(garmin_calls):
    result = activities.list_activities("2026-01-01", "2026-01-31", "strength_training")

    assert [a["id"] for a in result["activities"]] == [1000000002, 1000000000]
    assert result["count"] == 2


def test_list_activities_strength_wiring(garmin_calls):
    """Strength items get reps and exercises from summarizedExerciseSets, others do not."""
    raw = load("activities_by_date.json")
    by_id = {
        a["id"]: a for a in activities.list_activities("2026-01-01", "2026-01-31")["activities"]
    }

    strength = by_id[raw[0]["activityId"]]
    assert strength["exercises"] == shaping.summarized_strength(raw[0])["exercises"]
    assert strength["total_reps"] == raw[0]["totalReps"]
    assert "exercises" not in by_id[raw[1]["activityId"]]


def test_list_activities_end_to_end_leaks_no_personal_data(garmin_calls):
    result = call_tool("list_activities", {"start_date": "2026-01-01", "end_date": "2026-01-31"})

    assert result.structured_content["count"] == 3
    assert_no_personal_data(result, load("activities_by_date.json"))


def test_get_activity_end_to_end_leaks_no_personal_data(garmin_calls):
    result = call_tool("get_activity", {"activity_id": 1000000002})

    assert result.structured_content["sets"]
    raws = (load("activity_strength.json"), load("exercise_sets.json"))
    assert_no_personal_data(result, *raws)


def test_list_activities_limit(garmin_calls):
    result = activities.list_activities("2026-01-01", "2026-01-31", limit=1)

    assert [a["id"] for a in result["activities"]] == [1000000002]
    assert result["count"] == 1


def test_list_activities_end_defaults_to_today(garmin_calls, monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 20))

    activities.list_activities("2026-01-01")

    assert garmin_calls[0][1] == ("2026-01-01", "2026-01-20")


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("2026-1-5", "2026-01-31", "YYYY-MM-DD"),
        ("20260105", "2026-01-31", "YYYY-MM-DD"),
        ("2026-01-05", "yesterday", "YYYY-MM-DD"),
        ("2026-02-30", None, "YYYY-MM-DD"),
        ("2026-01-31", "2026-01-01", "after"),
        ("2026-01-01", "2026-04-03", "92 days"),
    ],
)
def test_list_activities_rejects_bad_dates(garmin_calls, start, end, message):
    with pytest.raises(InvalidArgument, match=message):
        activities.list_activities(start, end)

    assert garmin_calls == []


def test_list_activities_accepts_92_days(garmin_calls):
    activities.list_activities("2026-01-01", "2026-04-02")  # 92 days inclusive

    assert len(garmin_calls) == 1


@pytest.mark.parametrize("limit", [0, -1, 201])
def test_list_activities_rejects_bad_limit(garmin_calls, limit):
    with pytest.raises(ToolError, match="limit") as caught:
        call_tool("list_activities", {"start_date": "2026-01-01", "limit": limit})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert garmin_calls == []


@pytest.mark.parametrize("limit", [1, 200])
def test_list_activities_accepts_limit_bounds(garmin_calls, limit):
    arguments = {"start_date": "2026-01-01", "end_date": "2026-01-31", "limit": limit}
    result = call_tool("list_activities", arguments)

    assert not result.is_error


def test_get_activity_strength_includes_sets(garmin_calls):
    result = activities.get_activity(1000000002)

    assert garmin_calls == [
        ("get_activity", ("1000000002",), {"cache": auth.STABLE}),
        ("get_activity_exercise_sets", (1000000002,), {"cache": auth.STABLE}),
    ]
    assert result["type"] == "strength_training"
    assert [s["order"] for s in result["sets"]] == [1, 2, 3, 4]


def test_get_activity_strength_summary_from_sets(garmin_calls):
    """Real `get_activity` has no summarizedExerciseSets: exercises and reps come from the sets."""
    result = activities.get_activity(1000000002)
    details = shaping.strength_details(load("exercise_sets.json"))

    assert set(result) == {
        "id",
        "start",
        "type",
        "name",
        "duration_min",
        "avg_hr",
        "max_hr",
        "calories",
        "total_sets",
        "active_sets",
        "total_reps",
        "exercises",
        "sets",
    }
    assert result["exercises"] == details["exercises"]
    assert result["total_reps"] == details["total_reps"]
    assert result["sets"] == details["sets"]


def test_get_activity_non_strength_skips_sets(garmin_calls, monkeypatch):
    run = {"activityId": 7, "activityTypeDTO": {"typeKey": "running"}, "summaryDTO": {}}
    monkeypatch.setattr(auth, "call", lambda fn, /, *a, **k: garmin_calls.append((fn, a, k)) or run)

    result = activities.get_activity(7)

    assert [c[0] for c in garmin_calls] == ["get_activity"]
    assert "sets" not in result
    assert "exercises" not in result


@pytest.mark.parametrize("activity_id", [0, -5])
def test_get_activity_rejects_bad_id(garmin_calls, activity_id):
    with pytest.raises(ToolError, match="activity_id") as caught:
        call_tool("get_activity", {"activity_id": activity_id})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert garmin_calls == []


# F2: a parent type ("running", "cycling") includes its sub types.
def _activity(activity_id, type_id, type_key, parent_type_id):
    return {
        "activityId": activity_id,
        "activityType": {"typeId": type_id, "typeKey": type_key, "parentTypeId": parent_type_id},
        "startTimeLocal": "2026-01-10 08:00:00",
        "duration": 600.0,
    }


MIXED_ACTIVITIES = [
    _activity(1, 1, "running", 17),
    _activity(2, 18, "treadmill_running", 1),
    _activity(3, 6, "trail_running", 1),
    _activity(4, 10, "road_biking", 2),
    _activity(5, 25, "indoor_cycling", 2),
    _activity(6, 2, "cycling", 17),
    _activity(7, 13, "strength_training", 29),
    _activity(8, 9, "walking", 17),
]


@pytest.fixture
def mixed_calls(garmin_calls, monkeypatch):
    """Like garmin_calls, but the date range holds MIXED_ACTIVITIES."""
    responses = {
        "get_activities_by_date": MIXED_ACTIVITIES,
        "get_activity_types": load("activity_types.json"),
    }

    def fake_call(fn, /, *args, **kwargs):
        garmin_calls.append((fn, args, kwargs))
        return responses[fn]

    monkeypatch.setattr(auth, "call", fake_call)
    return garmin_calls


@pytest.mark.parametrize(
    ("activity_type", "expected_ids"),
    [
        ("running", [1, 2, 3]),
        ("cycling", [4, 5, 6]),
        ("trail_running", [3]),
        ("strength_training", [7]),
        ("fitness_equipment", [7]),
    ],
)
def test_list_activities_parent_type_includes_sub_types(mixed_calls, activity_type, expected_ids):
    result = activities.list_activities("2026-01-01", "2026-01-31", activity_type)

    assert [a["id"] for a in result["activities"]] == expected_ids


def test_list_activities_unknown_type_is_invalid_argument(mixed_calls):
    with pytest.raises(InvalidArgument, match="unknown activity_type 'jogging'"):
        activities.list_activities("2026-01-01", "2026-01-31", "jogging")

    assert [c[0] for c in mixed_calls] == ["get_activity_types"]


def test_list_activities_unknown_type_becomes_tool_error(mixed_calls):
    arguments = {"start_date": "2026-01-01", "end_date": "2026-01-31", "activity_type": "jogging"}
    with pytest.raises(ToolError, match="unknown activity_type") as caught:
        call_tool("list_activities", arguments)

    assert not isinstance(caught.value, UnexpectedToolError)


def test_list_activities_fetches_types_only_when_filtering(mixed_calls):
    activities.list_activities("2026-01-01", "2026-01-31")
    assert [c[0] for c in mixed_calls] == ["get_activities_by_date"]

    activities.list_activities("2026-01-01", "2026-01-31", "running")

    assert [c[0] for c in mixed_calls].count("get_activity_types") == 1


@pytest.fixture
def real_call(token_dir, garmin):
    """The real `auth.call` (FakeGarmin with saved tokens) serving MIXED_ACTIVITIES."""
    write_token_file(str(token_dir), FRESH_TOKENS)
    garmin.responses["get_activity_types"] = load("activity_types.json")
    garmin.responses["get_activities_by_date"] = MIXED_ACTIVITIES
    return garmin


def test_list_activities_type_list_is_cached_by_auth_call(real_call):
    """The type list is cached (policy STABLE): one Garmin call for several filtered calls."""
    activities.list_activities("2026-01-01", "2026-01-31", "running")
    activities.list_activities("2026-02-01", "2026-02-28", "cycling")
    result = activities.list_activities("2026-03-01", "2026-03-31", "strength_training")

    assert real_call.count("get_activity_types") == 1
    assert [a["id"] for a in result["activities"]] == [7]


@pytest.mark.parametrize(
    "answer",
    [GarminConnectConnectionError("503 Service Unavailable"), [], None],
    ids=["unavailable", "empty", "none"],
)
def test_list_activities_failed_type_list_is_not_cached(real_call, answer, caplog):
    """A failed or empty type list is asked again on the next filtered call, with a warning."""
    real_call.responses["get_activity_types"] = answer

    with caplog.at_level("WARNING", logger="garmin_mcp.tools.activities"):
        first = activities.list_activities("2026-01-01", "2026-01-31", "running")
        activities.list_activities("2026-01-01", "2026-01-31", "running")

    assert real_call.count("get_activity_types") == 2
    assert [a["id"] for a in first["activities"]] == [1]  # exact typeKey only
    assert "activity types" in caplog.text


def test_get_activity_by_id_is_cached_24_hours(real_call, monkeypatch):
    """Owner's decision 11.12.2026 (R1-2 rejected): a workout is corrected in Garmin Connect,
    if at all, before asking about it, so an activity and its sets are cached as STABLE (24 h):
    a repeat an hour later asks Garmin nothing new; after 24 h both are fetched again."""
    clock = [1000.0]
    monkeypatch.setattr(cache, "_now", lambda: clock[0])
    real_call.responses["get_activity"] = load("activity_strength.json")
    real_call.responses["get_activity_exercise_sets"] = load("exercise_sets.json")

    first = activities.get_activity(1000000002)
    clock[0] += 60 * 60
    assert activities.get_activity(1000000002) == first
    assert real_call.count("get_activity") == 1
    assert real_call.count("get_activity_exercise_sets") == 1

    clock[0] = 1000.0 + 24 * 60 * 60
    assert activities.get_activity(1000000002) == first
    assert real_call.count("get_activity") == 2
    assert real_call.count("get_activity_exercise_sets") == 2


# F1: a missing activity (Garmin 404) is a readable tool error, with the id as context.
def test_get_activity_not_found_names_the_id(monkeypatch):
    def not_found(fn, /, *args, **kwargs):
        raise auth.GarminNotFound()

    monkeypatch.setattr(auth, "call", not_found)

    with pytest.raises(ToolError) as caught:
        call_tool("get_activity", {"activity_id": 123})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert str(caught.value).endswith("Garmin has no such item (activity id 123)")


# R2-2: a 404 from the exercise sets of an existing activity does not claim the activity is missing.
def test_get_activity_sets_not_found_returns_summary_without_sets(monkeypatch, caplog):
    def fake_call(fn, /, *args, **kwargs):
        if fn == "get_activity_exercise_sets":
            raise auth.GarminNotFound()
        return load("activity_strength.json")

    monkeypatch.setattr(auth, "call", fake_call)

    with caplog.at_level("WARNING", logger="garmin_mcp.tools.activities"):
        result = activities.get_activity(1000000002)

    assert result["type"] == "strength_training"
    assert result["sets"] == []
    assert result["exercises"] == []
    assert result["total_reps"] is None
    assert "exercise sets" in caplog.text


# R2-3/R2-4: when the type list cannot be loaded, filter by exact typeKey and don't cache.
def _types_failure(kind):
    def fail():
        if kind == "not_found":
            raise auth.GarminNotFound()
        if kind == "unavailable":
            raise auth.GarminUnavailable("network down")
        return {"empty": [], "none": None, "dict": {"typeKey": "running"}}[kind]

    return fail


TYPE_FAILURES = ["not_found", "unavailable", "empty", "none", "dict"]


@pytest.fixture
def failing_types(mixed_calls, monkeypatch, request):
    """Like mixed_calls, but `get_activity_types` fails in the way given by the parameter."""
    fail = _types_failure(request.param)

    def fake_call(fn, /, *args, **kwargs):
        mixed_calls.append((fn, args, kwargs))
        if fn == "get_activity_types":
            return fail()
        return MIXED_ACTIVITIES

    monkeypatch.setattr(auth, "call", fake_call)
    return mixed_calls


@pytest.mark.parametrize("failing_types", TYPE_FAILURES, indirect=True)
def test_list_activities_type_list_failure_falls_back_to_exact_key(failing_types, caplog):
    with caplog.at_level("WARNING", logger="garmin_mcp.tools.activities"):
        running = activities.list_activities("2026-01-01", "2026-01-31", "running")
    unknown = activities.list_activities("2026-01-01", "2026-01-31", "jogging")

    assert [a["id"] for a in running["activities"]] == [1]
    assert unknown["activities"] == []
    assert "activity types" in caplog.text
    # Not cached: every filtered call tries the type list again.
    assert [c[0] for c in failing_types].count("get_activity_types") == 2


@pytest.mark.parametrize(
    "error",
    [auth.GarminRateLimited("slow down"), auth.GarminAuthRequired("Tokens rejected.")],
)
def test_list_activities_type_list_rate_limit_and_auth_propagate(monkeypatch, error):
    def fake_call(fn, /, *args, **kwargs):
        if fn == "get_activity_types":
            raise error
        return MIXED_ACTIVITIES

    monkeypatch.setattr(auth, "call", fake_call)

    with pytest.raises(type(error)):
        activities.list_activities("2026-01-01", "2026-01-31", "running")


def test_r1_login_failure_is_not_a_type_list_fallback(token_dir):
    """R1-1: a connection error during login aborts list_activities once; the type-list fallback
    does not swallow it and log in a second time for get_activities_by_date."""
    write_token_file(str(token_dir), FRESH_TOKENS)
    FakeGarmin.login_error = GarminConnectConnectionError("network down")

    with pytest.raises(ToolError, match="Could not reach Garmin to log in") as caught:
        call_tool(
            "list_activities",
            {"start_date": "2026-01-01", "end_date": "2026-01-31", "activity_type": "running"},
        )

    assert not isinstance(caught.value, UnexpectedToolError)
    assert FakeGarmin.total_login_calls() == 1
