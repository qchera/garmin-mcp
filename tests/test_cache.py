"""The in-memory response cache (`cache.py`, D7), through the real `auth.call`."""

from datetime import date

import pytest
from conftest import FRESH_TOKENS, FakeGarmin, write_token_file
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
)

from garmin_mcp import auth, cache, dates

TODAY = date(2026, 3, 15)
MINUTE = 60.0
HOUR = 60 * MINUTE


class Clock:
    """A settable stand-in for `cache._now` (wall-clock seconds)."""

    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


@pytest.fixture
def clock(monkeypatch, token_dir):
    """Saved tokens, a fixed today and a settable clock."""
    write_token_file(str(token_dir), FRESH_TOKENS)
    monkeypatch.setattr(dates, "today", lambda: TODAY)
    fake = Clock()
    monkeypatch.setattr(cache, "_now", fake)
    return fake


def test_repeated_past_range_makes_no_new_call(clock, garmin):
    first = auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")
    second = auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")

    assert garmin.count("get_activities_by_date") == 1
    assert second == first


def test_kwargs_are_part_of_the_key(clock, garmin):
    auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")
    auth.call("get_activities_by_date", "2026-01-01", "2026-01-31", activitytype="running")
    auth.call("get_activities_by_date", "2026-01-01", "2026-01-31", activitytype="running")
    auth.call("get_activities_by_date", "2026-01-01", "2026-02-01")

    assert garmin.count("get_activities_by_date") == 3


@pytest.mark.parametrize(
    ("method", "args", "kwargs", "ttl"),
    [
        ("get_user_summary", ("2026-03-13",), {}, 24 * HOUR),
        ("get_user_summary", ("2026-03-14",), {}, 10 * MINUTE),
        ("get_user_summary", ("2026-03-15",), {}, 10 * MINUTE),
        ("get_body_composition", ("2026-01-01", "2026-03-15"), {}, 10 * MINUTE),
        ("get_activities_by_date", ("2026-03-01", "2026-03-20"), {}, 10 * MINUTE),
        ("get_activity_types", (), {}, 10 * MINUTE),
        ("get_activities_by_date", ("2026-03-01",), {"enddate": "2026-03-13"}, 24 * HOUR),
        ("get_activities_by_date", ("2026-03-01",), {"enddate": "2026-03-14"}, 10 * MINUTE),
        ("get_activities_by_date", ("2026-03-01",), {"enddate": "2026-03-15"}, 10 * MINUTE),
        ("get_activity", ("123",), {"cache": auth.STABLE}, 24 * HOUR),
        ("get_activity_types", (), {"cache": auth.STABLE}, 24 * HOUR),
        ("get_user_summary", ("2026-03-15",), {"cache": auth.STABLE}, 24 * HOUR),
        ("download_activity", ("123", "ORIGINAL"), {"cache": False}, 0),
        ("get_user_summary", ("2026-03-14",), {"cache": False}, 0),
    ],
    ids=[
        "two-days-ago",
        "yesterday",
        "today",
        "end-today",
        "end-future",
        "no-date",
        "two-days-ago-in-kwargs",
        "yesterday-in-kwargs",
        "today-in-kwargs",
        "stable-activity",
        "stable-types",
        "stable-today",
        "uncached-download",
        "uncached-past-day",
    ],
)
def test_ttl_by_dates_and_policy(clock, garmin, method, args, kwargs, ttl):
    """Cached for exactly `ttl` seconds; 0 means every call asks Garmin."""
    auth.call(method, *args, **kwargs)
    clock.advance(max(ttl - 1, 0))
    auth.call(method, *args, **kwargs)
    assert garmin.count(method) == (1 if ttl else 2)

    if ttl:
        clock.advance(1)
        auth.call(method, *args, **kwargs)
        assert garmin.count(method) == 2


def test_range_ending_yesterday_is_short_and_two_days_ago_is_long(clock, garmin):
    """R1-3: the watch often syncs yesterday's steps, sleep, late activities or a weigh-in the
    next morning, so a range ending yesterday may still change: 10 minutes. A range ending two
    days before today is treated as final: 24 hours."""
    auth.call("get_body_composition", "2026-03-01", "2026-03-14")
    auth.call("get_activities_by_date", "2026-03-01", "2026-03-13")
    clock.advance(10 * MINUTE)
    auth.call("get_body_composition", "2026-03-01", "2026-03-14")
    auth.call("get_activities_by_date", "2026-03-01", "2026-03-13")

    assert garmin.count("get_body_composition") == 2
    assert garmin.count("get_activities_by_date") == 1


def test_cache_clock_is_the_wall_clock():
    """R1-1: the cache clock must keep running while the Mac sleeps. `time.monotonic` is
    `mach_absolute_time` on macOS, which stops during sleep: a 10-minute entry stored before
    the lid closed would still be live the next morning. `time.time` (wall clock) counts the
    sleep, so the entry expires. A backwards wall-clock jump can only keep an entry longer by
    that jump, which NTP keeps to seconds. This test runs without the `clock` fixture, which
    replaces `_now`."""
    import time

    assert cache._now is time.time


def test_cache_policy_is_not_passed_to_garmin(clock, garmin):
    auth.call("get_activity", "123", cache=auth.STABLE)
    auth.call("download_activity", "123", "ORIGINAL", cache=False)

    assert [c[2] for c in garmin.calls] == [{}, {}]


def test_unknown_cache_policy_is_refused(clock, garmin):
    with pytest.raises(ValueError, match="cache policy"):
        auth.call("get_activity", "123", cache="forever")

    assert garmin.calls == []


def test_errors_are_not_cached(clock, garmin):
    garmin.responses["get_user_summary"] = GarminConnectConnectionError("500 Server Error")
    with pytest.raises(auth.GarminUnavailable):
        auth.call("get_user_summary", "2026-03-14")

    del garmin.responses["get_user_summary"]
    result = auth.call("get_user_summary", "2026-03-14")

    assert result == {"method": "get_user_summary", "args": ["2026-03-14"]}
    assert garmin.count("get_user_summary") == 2


@pytest.mark.parametrize("empty", [None, {}, []], ids=["none", "dict", "list"])
def test_empty_results_are_not_cached(clock, garmin, empty):
    garmin.responses["get_user_summary"] = empty

    assert auth.call("get_user_summary", "2026-03-14") == empty
    assert auth.call("get_user_summary", "2026-03-14") == empty
    assert garmin.count("get_user_summary") == 2


def test_callables_are_not_cached(clock, garmin):
    def fetch(g, day):
        return g.get_user_summary(day)

    auth.call(fetch, "2026-03-14")
    auth.call(fetch, "2026-03-14")
    auth.call(lambda g, day: g.get_user_summary(day), "2026-03-14", cache=auth.STABLE)
    auth.call(lambda g, day: g.get_user_summary(day), "2026-03-14", cache=auth.STABLE)

    assert garmin.count("get_user_summary") == 4


def test_least_recently_used_entry_is_evicted_beyond_the_bound(clock, garmin, monkeypatch):
    monkeypatch.setattr(cache, "MAX_ENTRIES", 3)
    for day in ["2026-03-01", "2026-03-02", "2026-03-03"]:
        auth.call("get_user_summary", day)

    auth.call("get_user_summary", "2026-03-01")  # a hit: now the most recently used
    auth.call("get_user_summary", "2026-03-04")  # evicts 03-02, the least recently used
    assert garmin.count("get_user_summary") == 4

    auth.call("get_user_summary", "2026-03-01")  # still cached
    auth.call("get_user_summary", "2026-03-03")  # still cached
    assert garmin.count("get_user_summary") == 4

    auth.call("get_user_summary", "2026-03-02")  # evicted: asked again
    assert garmin.count("get_user_summary") == 5


def test_expired_entries_at_the_front_are_dropped_on_put(clock, garmin):
    auth.call("get_user_summary", "2026-03-14")  # 10 minutes (yesterday)
    auth.call("get_user_summary", "2026-03-13")  # 24 hours
    clock.advance(10 * MINUTE)

    auth.call("get_user_summary", "2026-03-12")

    assert [k[1] for k in cache._entries] == [("2026-03-13",), ("2026-03-12",)]


def test_cache_is_cleared_when_garmin_rejects_the_tokens(clock, garmin):
    auth.call("get_user_summary", "2026-03-14")
    garmin.responses["get_body_composition"] = GarminConnectAuthenticationError(
        "Authentication failed: 401 Unauthorized"
    )
    with pytest.raises(auth.GarminAuthRequired):
        auth.call("get_body_composition", "2026-03-01", "2026-03-14")

    auth.call("get_user_summary", "2026-03-14")

    assert garmin.count("get_user_summary") == 2
    assert len(FakeGarmin.instances) == 2  # logged in again


def test_cache_is_cleared_when_the_token_file_changes(clock, garmin, token_dir):
    auth.call("get_user_summary", "2026-03-14")
    token_file = auth.saved_token_file(token_dir)
    replacement = token_file.with_name("replacement.json")
    replacement.write_text('{"di_token": "other"}')
    replacement.replace(token_file)

    auth.call("get_user_summary", "2026-03-14")

    assert garmin.count("get_user_summary") == 2
    assert len(FakeGarmin.instances) == 2


def test_result_of_a_call_running_while_the_cache_is_cleared_is_not_stored(clock, garmin):
    """A call that started before the client was dropped must not refill the cache."""

    def answer_and_clear(self, day):
        garmin.calls.append(("get_user_summary", (day,), {}))
        cache.clear()
        return {"day": day}

    FakeGarmin.get_user_summary = answer_and_clear  # restored by the `garmin` fixture

    auth.call("get_user_summary", "2026-03-14")
    auth.call("get_user_summary", "2026-03-14")

    assert garmin.count("get_user_summary") == 2


def test_mutating_a_result_does_not_change_the_cache(clock, garmin):
    garmin.responses["get_activities_by_date"] = [{"activityId": 1, "name": "x"}]

    first = auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")
    first[0]["name"] = "changed"
    second = auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")
    second.append({"activityId": 2})
    third = auth.call("get_activities_by_date", "2026-01-01", "2026-01-31")

    assert third == [{"activityId": 1, "name": "x"}]
    assert garmin.count("get_activities_by_date") == 1


def test_unhashable_arguments_pass_through_uncached(clock, garmin):
    auth.call("get_user_summary", ["2026-03-14"])
    auth.call("get_user_summary", ["2026-03-14"])

    assert garmin.count("get_user_summary") == 2
