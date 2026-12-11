"""download_activity_fit and exercise_history, with `auth.call` replaced (no network)."""

import io
import zipfile
from datetime import date

import pytest
from conftest import assert_no_personal_data, call_tool, serve
from garminconnect import Garmin
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from garmin_mcp import auth, dates
from garmin_mcp.tools import InvalidArgument, activities

FIT_BYTES = b"\x0e\x10synthetic-fit-payload" * 10


def make_zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def fit_dir(tmp_path, monkeypatch):
    directory = tmp_path / "fit" / "nested"
    monkeypatch.setenv("GARMIN_FIT_DIR", str(directory))
    return directory


# --- download_activity_fit ---------------------------------------------------------------


def test_download_writes_single_fit_named_by_id(monkeypatch, fit_dir):
    calls = serve(monkeypatch, make_zip({"20000000001_ACTIVITY.fit": FIT_BYTES}))

    result = activities.download_activity_fit(1000000002)

    assert calls == [
        (
            "download_activity",
            ("1000000002", Garmin.ActivityDownloadFormat.ORIGINAL),
            {"cache": False},  # a binary download is never cached
        )
    ]
    path = fit_dir / "1000000002.fit"
    assert result == {"path": str(path), "size_bytes": len(FIT_BYTES)}
    assert path.read_bytes() == FIT_BYTES
    assert sorted(p.name for p in fit_dir.iterdir()) == ["1000000002.fit"]  # nothing else


def test_download_default_dir_is_under_home(monkeypatch, isolated_env):
    serve(monkeypatch, make_zip({"a.fit": FIT_BYTES}))

    result = activities.download_activity_fit(5)

    expected = isolated_env / "Health" / "garmin-fit" / "5.fit"
    assert result["path"] == str(expected)
    assert expected.read_bytes() == FIT_BYTES


def test_download_expands_tilde_in_fit_dir(monkeypatch, isolated_env):
    monkeypatch.setenv("GARMIN_FIT_DIR", "~/fits")
    serve(monkeypatch, make_zip({"a.fit": FIT_BYTES}))

    result = activities.download_activity_fit(6)

    assert result["path"] == str(isolated_env / "fits" / "6.fit")


@pytest.mark.parametrize("evil", ["../../escaped.fit", "/tmp/absolute-escape.fit", "a/../../x.fit"])
def test_download_ignores_member_path_traversal(monkeypatch, fit_dir, tmp_path, evil):
    serve(monkeypatch, make_zip({evil: FIT_BYTES, "../../notes.txt": b"x"}))

    result = activities.download_activity_fit(7)

    assert result["path"] == str(fit_dir / "7.fit")
    written = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file())
    assert written == [str((fit_dir / "7.fit").relative_to(tmp_path))]


def test_download_ignores_non_fit_members(monkeypatch, fit_dir):
    serve(monkeypatch, make_zip({"readme.txt": b"hello", "track.FIT": FIT_BYTES}))

    activities.download_activity_fit(8)

    assert sorted(p.name for p in fit_dir.iterdir()) == ["8.fit"]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (make_zip({"readme.txt": b"x"}), "no .fit file"),
        (make_zip({"a.fit": b"1", "b.fit": b"2"}), "2 .fit files"),
        (b"not a zip at all", "not a zip"),
        (b"", "not a zip"),
    ],
)
def test_download_unusable_archive_is_invalid_argument(monkeypatch, fit_dir, payload, message):
    serve(monkeypatch, payload)

    with pytest.raises(InvalidArgument, match=message):
        activities.download_activity_fit(9)

    assert not (fit_dir / "9.fit").exists()


def test_download_not_found_names_the_id(monkeypatch, fit_dir):
    serve(monkeypatch, auth.GarminNotFound())

    with pytest.raises(ToolError) as caught:
        call_tool("download_activity_fit", {"activity_id": 404})

    assert not isinstance(caught.value, UnexpectedToolError)
    assert str(caught.value).endswith("Garmin has no such item (activity id 404)")
    assert not fit_dir.exists()  # nothing created when Garmin fails


@pytest.mark.parametrize("activity_id", [0, -1])
def test_download_rejects_bad_id(monkeypatch, fit_dir, activity_id):
    calls = serve(monkeypatch, make_zip({"a.fit": FIT_BYTES}))

    with pytest.raises(ToolError, match="activity_id"):
        call_tool("download_activity_fit", {"activity_id": activity_id})
    assert calls == []


def test_download_end_to_end_returns_path_and_size(monkeypatch, fit_dir):
    serve(monkeypatch, make_zip({"a.fit": FIT_BYTES}))

    result = call_tool("download_activity_fit", {"activity_id": 11})

    assert result.structured_content == {
        "path": str(fit_dir / "11.fit"),
        "size_bytes": len(FIT_BYTES),
    }


# --- exercise_history --------------------------------------------------------------------


def _session(activity_id, start, name, exercises, type_key="strength_training"):
    return {
        "activityId": activity_id,
        "activityName": name,
        "activityType": {"typeId": 13, "typeKey": type_key, "parentTypeId": 29},
        "startTimeLocal": start,
        "ownerId": 99999,
        "ownerFullName": "Test Person",
        "ownerDisplayName": "test-display-name",
        "summarizedExerciseSets": [
            {
                "category": category,
                "subCategory": sub,
                "sets": sets,
                "reps": reps,
                "volume": volume,
                "maxWeight": max_weight,
                "duration": 60000.0,
            }
            for category, sub, sets, reps, volume, max_weight in exercises
        ],
    }


# Newest first, as Garmin returns them.
SESSIONS = [
    _session(
        1000000013,
        "2026-01-20 18:00:00",
        "CT1",
        [
            ("BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", 4, 36, 864000.0, 25000.0),
            ("BENCH_PRESS", "BARBELL_BENCH_PRESS", 3, 24, 1440000.0, 62500.0),
        ],
    ),
    {
        "activityId": 1000000012,
        "activityName": "Test Run",
        "activityType": {"typeId": 1, "typeKey": "running", "parentTypeId": 17},
        "startTimeLocal": "2026-01-15 07:00:00",
        "ownerId": 99999,
    },
    _session(
        1000000011,
        "2026-01-13 18:00:00",
        "CT2",
        [("ROW", "BENT_OVER_ROW", 3, 30, 900000.0, 30000.0)],
    ),
    _session(
        1000000010,
        "2026-01-06 18:00:00",
        "CT1",
        [
            ("BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", 4, 40, 880000.0, 22500.0),
            ("LATERAL_RAISE", None, 3, 30, 0.0, None),
        ],
    ),
]


@pytest.fixture
def history_calls(monkeypatch):
    return serve(monkeypatch, SESSIONS)


@pytest.mark.parametrize(
    "query",
    [
        "INCLINE_DUMBBELL_BENCH_PRESS",
        "incline_dumbbell_bench_press",
        "incline dumbbell bench press",
        "  Incline Dumbbell  Bench_Press ",
    ],
)
def test_history_matches_sub_category_variants(history_calls, query):
    result = activities.exercise_history(query, "2026-01-01", "2026-01-31")

    assert history_calls == [
        (
            "get_activities_by_date",
            ("2026-01-01", "2026-01-31"),
            {"activitytype": "fitness_equipment"},
        )
    ]
    assert result["count"] == 2
    assert result["sessions"] == [
        {
            "date": "2026-01-06",
            "activity_id": 1000000010,
            "activity_name": "CT1",
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "sets": 4,
            "reps": 40,
            "volume_kg": 880.0,
            "max_weight_kg": 22.5,
        },
        {
            "date": "2026-01-20",
            "activity_id": 1000000013,
            "activity_name": "CT1",
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "sets": 4,
            "reps": 36,
            "volume_kg": 864.0,
            "max_weight_kg": 25.0,
        },
    ]


def test_history_matches_category_with_every_sub_exercise(history_calls):
    result = activities.exercise_history("bench press", "2026-01-01", "2026-01-31")

    assert [(s["date"], s["exercise"]) for s in result["sessions"]] == [
        ("2026-01-06", "INCLINE_DUMBBELL_BENCH_PRESS"),
        ("2026-01-20", "INCLINE_DUMBBELL_BENCH_PRESS"),
        ("2026-01-20", "BARBELL_BENCH_PRESS"),
    ]


def test_history_exercise_without_sub_category_uses_category(history_calls):
    result = activities.exercise_history("lateral_raise", "2026-01-01", "2026-01-31")

    assert result["sessions"][0]["exercise"] == "LATERAL_RAISE"
    assert result["sessions"][0]["max_weight_kg"] is None


def test_history_includes_non_strength_fitness_equipment_with_matching_sets(monkeypatch):
    """Garmin filters by fitness_equipment (D7); any activity there with matching sets counts."""
    hiit = _session(
        1000000020,
        "2026-01-21 18:00:00",
        "HIIT",
        [("BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", 1, 10, 100000.0, 10000.0)],
        type_key="hiit",
    )
    serve(monkeypatch, [hiit, *SESSIONS])

    result = activities.exercise_history("incline_dumbbell_bench_press", "2026-01-01", "2026-01-31")

    assert [s["activity_id"] for s in result["sessions"]] == [1000000010, 1000000013, 1000000020]


def test_history_no_match_lists_seen_exercises(history_calls):
    with pytest.raises(InvalidArgument) as caught:
        activities.exercise_history("squat", "2026-01-01", "2026-01-31")

    message = str(caught.value)
    assert "squat" in message
    for key in ("INCLINE_DUMBBELL_BENCH_PRESS", "BARBELL_BENCH_PRESS", "BENT_OVER_ROW"):
        assert key in message
    assert "LATERAL_RAISE" in message
    assert "Exercises recorded: " in message  # no "(first 20 of N)" for a short list


def test_history_no_match_lists_at_most_20_keys(monkeypatch):
    many = [("CAT", f"EXERCISE_{i:02d}", 1, 1, 0.0, None) for i in range(30)]
    serve(monkeypatch, [_session(1, "2026-01-02 10:00:00", "CT1", many)])

    with pytest.raises(InvalidArgument) as caught:
        activities.exercise_history("squat", "2026-01-01", "2026-01-31")

    message = str(caught.value)
    assert sum(f"EXERCISE_{i:02d}" in message for i in range(30)) == 20
    assert "Exercises recorded (first 20 of 30): EXERCISE_00, " in message


def test_history_no_strength_sessions_at_all(monkeypatch):
    serve(monkeypatch, [])

    with pytest.raises(InvalidArgument, match="No strength exercises"):
        activities.exercise_history("squat", "2026-01-01", "2026-01-31")


def test_history_no_match_is_tool_error(history_calls):
    arguments = {"exercise": "squat", "start_date": "2026-01-01", "end_date": "2026-01-31"}
    with pytest.raises(ToolError, match="squat") as caught:
        call_tool("exercise_history", arguments)

    assert not isinstance(caught.value, UnexpectedToolError)


@pytest.mark.parametrize("query", ["", "   ", "_"])
def test_history_rejects_empty_exercise(history_calls, query):
    with pytest.raises(InvalidArgument, match="exercise"):
        activities.exercise_history(query, "2026-01-01", "2026-01-31")

    assert history_calls == []


def test_history_range_limit(history_calls):
    activities.exercise_history("bench_press", "2025-01-01", "2026-01-01")  # 366 days
    with pytest.raises(InvalidArgument, match="366 days"):
        activities.exercise_history("bench_press", "2025-01-01", "2026-01-02")

    assert len(history_calls) == 1


def test_history_end_defaults_to_today(history_calls, monkeypatch):
    monkeypatch.setattr(dates, "today", lambda: date(2026, 1, 31))

    activities.exercise_history("bench_press", "2026-01-01")

    assert history_calls[0][1] == ("2026-01-01", "2026-01-31")


def test_history_end_to_end_leaks_no_personal_data(history_calls):
    arguments = {"exercise": "bench_press", "start_date": "2026-01-01", "end_date": "2026-01-31"}
    result = call_tool("exercise_history", arguments)

    assert not result.is_error
    assert_no_personal_data(result, SESSIONS)
