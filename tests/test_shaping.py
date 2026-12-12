"""Shaping of raw Garmin activity JSON. Fixtures are synthetic, in the shape Garmin returns."""

import json

import pytest
from conftest import load, personal_values

from garmin_mcp import shaping

SUMMARY_KEYS = {"id", "start", "type", "name", "duration_min", "avg_hr", "max_hr", "calories"}
STRENGTH_KEYS = SUMMARY_KEYS | {"total_sets", "active_sets"}
EXERCISE_KEYS = {"category", "exercise", "sets", "reps", "volume_kg", "max_weight_kg"}


@pytest.fixture
def activities():
    return load("activities_by_date.json")


@pytest.fixture
def sets_raw():
    return load("exercise_sets.json")


def walk_keys(value):
    """Every dict key anywhere in a nested value."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_keys(item)


def test_grams_to_kg():
    assert shaping.grams_to_kg(22500.0) == 22.5
    assert shaping.grams_to_kg(7500) == 7.5
    assert shaping.grams_to_kg(24999.6) == 25.0
    assert shaping.grams_to_kg(1234) == 1.23
    assert shaping.grams_to_kg(None) is None


def test_strength_summary_fields(activities):
    summary = shaping.activity_summary(activities[0])

    assert set(summary) == STRENGTH_KEYS
    assert summary["id"] == 1000000002
    assert summary["start"] == "2026-01-15 18:30:00"
    assert summary["type"] == "strength_training"
    assert summary["name"] == "Test Strength"
    assert summary["duration_min"] == 62.1
    assert summary["avg_hr"] == 112.0
    assert summary["max_hr"] == 158.0
    assert summary["calories"] == 410.0
    assert summary["total_sets"] == 9
    assert summary["active_sets"] == 7


def test_summarized_strength_reps_and_exercises_in_kg(activities):
    strength = shaping.summarized_strength(activities[0])

    assert strength["total_reps"] == 70
    assert strength["exercises"] == [
        {
            "category": "LATERAL_RAISE",
            "exercise": "ONE_ARM_CABLE_LATERAL_RAISE",
            "sets": 3,
            "reps": 30,
            "volume_kg": 150.0,
            "max_weight_kg": 5.0,
        },
        {
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "sets": 4,
            "reps": 40,
            "volume_kg": 880.0,
            "max_weight_kg": 22.5,
        },
    ]


def test_non_strength_summary_has_no_strength_fields(activities):
    summary = shaping.activity_summary(activities[1])

    assert set(summary) == SUMMARY_KEYS
    assert summary["type"] == "running"
    assert summary["duration_min"] == 30.0


def test_summarized_strength_without_summary_fields():
    assert shaping.summarized_strength({}) == {"total_reps": None, "exercises": []}


SHAPED_OUTPUTS = {
    "list-strength": lambda: [
        shaping.activity_summary(load("activities_by_date.json")[0]),
        shaping.summarized_strength(load("activities_by_date.json")[0]),
    ],
    "list-running": lambda: shaping.activity_summary(load("activities_by_date.json")[1]),
    "list-third": lambda: shaping.activity_summary(load("activities_by_date.json")[2]),
    "single": lambda: shaping.activity_summary(load("activity_strength.json")),
    "sets": lambda: shaping.strength_details(load("exercise_sets.json")),
}


@pytest.mark.parametrize("name", SHAPED_OUTPUTS)
def test_shaping_allow_list_drops_personal_and_unknown_fields(name):
    """The allow-list is the one guard against personal fields: owner*, userProfileId, GPS..."""
    shaped = SHAPED_OUTPUTS[name]()
    keys = set(walk_keys(shaped))
    text = json.dumps(shaped)

    assert not [key for key in keys if key.lower().startswith("owner")]
    for raw_only in (
        "userProfileId",
        "locationName",
        "deviceId",
        "startLatitude",
        "startTimeGMT",
        "distance",
        "metadataDTO",
    ):
        assert raw_only not in keys
    for raw_name in ("activities_by_date.json", "activity_strength.json"):
        for value in personal_values(load(raw_name)):
            assert value not in text


def test_fixtures_carry_personal_fields():
    """Guards the leak tests: they only prove something while the fixtures hold personal data."""
    assert personal_values(load("activities_by_date.json"))
    assert "userProfileId" in load("activity_strength.json")


def test_summary_from_single_activity_shape():
    """`get_activity` nests the type in activityTypeDTO and the numbers in summaryDTO."""
    summary = shaping.activity_summary(load("activity_strength.json"))

    assert summary["id"] == 1000000002
    assert summary["type"] == "strength_training"
    assert summary["name"] == "Test Strength"
    assert summary["start"] == "2026-01-15T18:30:00.0"
    assert summary["duration_min"] == 62.1
    assert summary["avg_hr"] == 112.0
    # Only the common strength fields: get_activity adds total_reps and exercises from the
    # exercise sets (strength_details), with no placeholder here to overwrite.
    assert set(summary) == STRENGTH_KEYS


def test_summary_tolerates_missing_fields():
    summary = shaping.activity_summary({"activityId": 5})

    assert summary == {
        "id": 5,
        "start": None,
        "type": None,
        "name": None,
        "duration_min": None,
        "avg_hr": None,
        "max_hr": None,
        "calories": None,
    }


def test_strength_details_sets_active_only_in_order_with_rest(sets_raw):
    sets = shaping.strength_details(sets_raw)["sets"]

    assert sets == [
        {
            "order": 1,
            "category": "WARM_UP",
            "exercise": None,
            "reps": None,
            "weight_kg": None,
            "duration_s": 300.5,
            "rest_s": 60.0,
            "warmup": True,
        },
        {
            "order": 2,
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "reps": 10,
            "weight_kg": 22.5,
            "duration_s": 42.1,
            "rest_s": 95.3,
            "warmup": False,
        },
        {
            "order": 3,
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "reps": 8,
            "weight_kg": 25.0,
            "duration_s": 40.0,
            "rest_s": None,
            "warmup": False,
        },
        {
            "order": 4,
            "category": "LATERAL_RAISE",
            "exercise": "ONE_ARM_CABLE_LATERAL_RAISE",
            "reps": 12,
            "weight_kg": 5.0,
            "duration_s": 35.0,
            "rest_s": 70.0,
            "warmup": False,
        },
    ]


def test_strength_details_exercises_exclude_warmup(sets_raw):
    details = shaping.strength_details(sets_raw)

    assert details["total_reps"] == 30
    assert details["exercises"] == [
        {
            "category": "BENCH_PRESS",
            "exercise": "INCLINE_DUMBBELL_BENCH_PRESS",
            "sets": 2,
            "reps": 18,
            "volume_kg": 425.0,
            "max_weight_kg": 25.0,
        },
        {
            "category": "LATERAL_RAISE",
            "exercise": "ONE_ARM_CABLE_LATERAL_RAISE",
            "sets": 1,
            "reps": 12,
            "volume_kg": 60.0,
            "max_weight_kg": 5.0,
        },
    ]


def test_strength_details_groups_by_category_and_name_in_first_appearance_order():
    def active(category, name, reps, weight):
        exercise = {"category": category, "name": name, "probability": 100.0}
        return {
            "exercises": [exercise],
            "setType": "ACTIVE",
            "repetitionCount": reps,
            "weight": weight,
        }

    raw = {
        "exerciseSets": [
            active("PULL_UP", "PULL_UP", 8, None),
            active("ROW", "CABLE_ROW", 10, 40000.0),
            active("PULL_UP", "PULL_UP", 6, None),
            active("ROW", "DUMBBELL_ROW", 12, 20000.0),
            active("ROW", "CABLE_ROW", None, 45000.0),
        ]
    }

    details = shaping.strength_details(raw)

    assert details["total_reps"] == 36
    assert details["exercises"] == [
        # Bodyweight: no weight recorded, so no volume and no max weight.
        {
            "category": "PULL_UP",
            "exercise": "PULL_UP",
            "sets": 2,
            "reps": 14,
            "volume_kg": 0.0,
            "max_weight_kg": None,
        },
        # A set without reps still counts as a set and for max weight, not for volume.
        {
            "category": "ROW",
            "exercise": "CABLE_ROW",
            "sets": 2,
            "reps": 10,
            "volume_kg": 400.0,
            "max_weight_kg": 45.0,
        },
        {
            "category": "ROW",
            "exercise": "DUMBBELL_ROW",
            "sets": 1,
            "reps": 12,
            "volume_kg": 240.0,
            "max_weight_kg": 20.0,
        },
    ]


def test_both_strength_sources_build_the_same_exercise_shape(activities, sets_raw):
    listed = shaping.summarized_strength(activities[0])["exercises"]
    detailed = shaping.strength_details(sets_raw)["exercises"]

    assert listed and detailed
    assert all(set(item) == EXERCISE_KEYS for item in listed + detailed)


def test_strength_details_drop_raw_fields(sets_raw):
    keys = set(walk_keys(shaping.strength_details(sets_raw)))

    for raw_only in (
        "velocity",
        "meanVelocity",
        "power",
        "messageIndex",
        "wktStepIndex",
        "startTime",
        "probability",
        "setType",
        "activityId",
    ):
        assert raw_only not in keys


def test_strength_details_empty_or_missing():
    empty = {"total_reps": 0, "exercises": [], "sets": []}
    assert shaping.strength_details({"activityId": 1, "exerciseSets": []}) == empty
    assert shaping.strength_details({"activityId": 1, "exerciseSets": None}) == empty
    assert shaping.strength_details(None) == empty


def test_is_strength(activities):
    assert shaping.is_strength(shaping.activity_summary(activities[0]))
    assert not shaping.is_strength(shaping.activity_summary(activities[1]))


# --- training readiness and status (D10): ids and personal fields stay out ----------------

DEVICE_IDS = ("1234567890", "1234567891")


def test_training_readiness_drops_personal_and_device_fields():
    raw = load("training_readiness_range.json")[0]
    entry = shaping.training_readiness(raw, raw["calendarDate"])
    keys = set(walk_keys(entry))
    text = json.dumps(entry)

    for raw_only in (
        "deviceId",
        "userProfilePK",
        "primaryActivityTracker",
        "inputContext",
        "timestamp",
    ):
        assert raw_only not in keys
    assert str(raw["userProfilePK"]) not in text
    assert raw["timestamp"] not in text  # the GMT time; only timestampLocal is kept
    for device_id in DEVICE_IDS:
        assert device_id not in text


def test_training_status_drops_device_ids_user_ids_devices_and_acclimation():
    raw = load("training_status.json")
    status = shaping.training_status(raw, "2026-01-10")
    keys = set(walk_keys(status))
    text = json.dumps(status)

    for device_id in DEVICE_IDS:
        assert device_id not in keys  # the maps are keyed by device id
        assert device_id not in text
    assert str(raw["userId"]) not in text
    for raw_only in ("deviceName", "imageURL", "Test Watch", "example.invalid", "4321"):
        assert raw_only not in text
    for raw_only in ("acclimat", "altitude", "heat"):
        assert raw_only not in text.lower()
    for raw_only in ("recordedDevices", "userId", "deviceId", "primaryTrainingDevice"):
        assert raw_only not in keys


def test_training_fixtures_carry_personal_fields():
    """Guards the tests above: they only prove something while the fixtures hold the ids."""
    readiness = load("training_readiness_range.json")
    assert all("userProfilePK" in e and "deviceId" in e for e in readiness)
    status = json.dumps(load("training_status.json"))
    for needle in (*DEVICE_IDS, "userId", "deviceName", "imageURL", "currentAltitude"):
        assert needle in status
