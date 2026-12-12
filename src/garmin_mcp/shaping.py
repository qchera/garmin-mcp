"""Shaping of raw Garmin JSON into compact tool output.

Pure functions: they pick known fields by name (an allow-list), so personal fields such as
`ownerFullName`, `ownerDisplayName` or `ownerProfileImageUrl*` and any field Garmin adds later
never reach tool output (activities carry `owner*`, health responses `userProfileId`,
`userProfilePK` or `userProfilePk`). Garmin reports weights and volume in grams; output is in kg.
"""

from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

STRENGTH_TYPE_KEY = "strength_training"
WARM_UP_CATEGORY = "WARM_UP"


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _minutes(seconds: float | None) -> float | None:
    return _round(None if seconds is None else seconds / 60)


def grams_to_kg(grams: float | None) -> float | None:
    """Grams (Garmin's unit for weight and volume) to kg, rounded to 2 decimals."""
    return _round(None if grams is None else grams / 1000, 2)


def _flatten_activity(raw: dict[str, Any]) -> dict[str, Any]:
    """Bring both activity shapes to the list shape.

    `get_activities_by_date` items keep everything at the top level with `activityType`;
    `get_activity` nests the type in `activityTypeDTO` and the numbers in `summaryDTO`.
    """
    flat = dict(raw.get("summaryDTO") or {})
    flat.update({k: v for k, v in raw.items() if k != "summaryDTO"})
    if not flat.get("activityType"):
        flat["activityType"] = raw.get("activityTypeDTO")
    return flat


def exercise_row(
    category: Any, name: Any, sets: Any, reps: Any, volume_g: float | None, max_weight_g: Any
) -> dict[str, Any]:
    """One per-exercise summary entry, the same shape for every source (and exercise_history)."""
    return {
        "category": category,
        "exercise": name,
        "sets": sets,
        "reps": reps,
        "volume_kg": grams_to_kg(volume_g),
        "max_weight_kg": grams_to_kg(max_weight_g),
    }


def activity_summary(raw: dict[str, Any]) -> dict[str, Any]:
    """Compact summary of one activity, from either `get_activities_by_date` or `get_activity`.

    Strength activities also get `total_sets` and `active_sets`. Reps and the per-exercise
    summary come from one source per tool: `summarized_strength` (list endpoint) or
    `strength_details` (`get_activity`).
    """
    flat = _flatten_activity(raw)
    summary: dict[str, Any] = {
        "id": flat.get("activityId"),
        "start": flat.get("startTimeLocal"),
        "type": (flat.get("activityType") or {}).get("typeKey"),
        "name": flat.get("activityName"),
        "duration_min": _minutes(flat.get("duration")),
        "avg_hr": flat.get("averageHR"),
        "max_hr": flat.get("maxHR"),
        "calories": flat.get("calories"),
    }
    if is_strength(summary):
        summary["total_sets"] = flat.get("totalSets")
        summary["active_sets"] = flat.get("activeSets")
    return summary


def summarized_strength(raw: dict[str, Any]) -> dict[str, Any]:
    """`total_reps` and `exercises` of a `get_activities_by_date` item.

    From `totalReps` and `summarizedExerciseSets`, which only the list endpoint returns.
    """
    return {
        "total_reps": raw.get("totalReps"),
        "exercises": [
            exercise_row(
                item.get("category"),
                item.get("subCategory"),
                item.get("sets"),
                item.get("reps"),
                item.get("volume"),
                item.get("maxWeight"),
            )
            for item in raw.get("summarizedExerciseSets") or []
        ],
    }


def is_strength(summary: dict[str, Any]) -> bool:
    """Whether a shaped summary is a strength training activity."""
    return summary.get("type") == STRENGTH_TYPE_KEY


def _main_exercise(raw_set: dict[str, Any]) -> dict[str, Any]:
    """The exercise Garmin rates most probable for a set (the first one on a tie)."""
    candidates = raw_set.get("exercises") or []
    if not candidates:
        return {}
    return max(candidates, key=lambda e: e.get("probability") or 0)


def _rest_after(following: dict[str, Any] | None) -> float | None:
    """Duration of the set after an active set if it is a REST set, else None."""
    if following is None or following.get("setType") != "REST":
        return None
    return _round(following.get("duration"))


def strength_details(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Total reps, a per-exercise summary and the ordered ACTIVE sets of a strength activity.

    Built from `get_activity_exercise_sets`: Garmin's `get_activity` has no
    `summarizedExerciseSets` and no `totalReps`. `rest_s` is the duration of the REST set right
    after an active set (None if the next set is not a rest). Warm-up sets (category WARM_UP)
    are listed with `warmup: true` and left out of `total_reps` and `exercises`. Exercises are
    keyed by category + exercise name in first-appearance order; `volume_kg` sums reps x weight
    over sets with both, `max_weight_kg` is None when no set recorded a weight.
    """
    raw_sets = (raw or {}).get("exerciseSets") or []
    sets: list[dict[str, Any]] = []
    totals: dict[tuple[Any, Any], dict[str, Any]] = {}

    for raw_set, following in pairwise([*raw_sets, None]):
        if raw_set.get("setType") != "ACTIVE":
            continue
        exercise = _main_exercise(raw_set)
        category, name = exercise.get("category"), exercise.get("name")
        warmup = category == WARM_UP_CATEGORY
        reps = raw_set.get("repetitionCount")
        weight_g = raw_set.get("weight")
        sets.append(
            {
                "order": len(sets) + 1,
                "category": category,
                "exercise": name,
                "reps": reps,
                "weight_kg": grams_to_kg(weight_g),
                "duration_s": _round(raw_set.get("duration")),
                "rest_s": _rest_after(following),
                "warmup": warmup,
            }
        )
        if warmup:
            continue
        item = totals.setdefault(
            (category, name), {"sets": 0, "reps": 0, "volume_g": 0.0, "max_weight_g": None}
        )
        item["sets"] += 1
        item["reps"] += reps or 0
        if weight_g:
            item["volume_g"] += (reps or 0) * weight_g
            item["max_weight_g"] = max(item["max_weight_g"] or 0, weight_g)

    exercises = [
        exercise_row(
            category, name, item["sets"], item["reps"], item["volume_g"], item["max_weight_g"]
        )
        for (category, name), item in totals.items()
    ]
    return {
        "total_reps": sum(item["reps"] for item in exercises),
        "exercises": exercises,
        "sets": sets,
    }


# --- health ------------------------------------------------------------------------------

# Output name -> Garmin's seconds field in `get_user_summary`.
_STRESS_DURATIONS = {
    "rest": "restStressDuration",
    "low": "lowStressDuration",
    "medium": "mediumStressDuration",
    "high": "highStressDuration",
    "activity": "activityStressDuration",
    "uncategorized": "uncategorizedStressDuration",
}


def _unless_empty(entry: dict[str, Any], keep_empty: bool) -> dict[str, Any] | None:
    """`entry`, or None when it holds nothing but its date (a dict of nulls, nested too, counts
    as null) and `keep_empty` is false."""
    if keep_empty:
        return entry
    has_data = any(not _is_null(value) for key, value in entry.items() if key != "date")
    return entry if has_data else None


def _is_null(value: Any) -> bool:
    """None, or a dict whose values are all null (recursively)."""
    if isinstance(value, dict):
        return all(_is_null(v) for v in value.values())
    return value is None


def _stress_level(value: Any) -> Any:
    """Garmin's stress level; its negative codes (-1, -2: too little data) become None."""
    return None if isinstance(value, int | float) and value < 0 else value


def daily_summary(
    raw: dict[str, Any] | None, day: str, *, keep_empty: bool = False
) -> dict[str, Any] | None:
    """Compact daily summary from `get_user_summary`; None for a day without data.

    With `keep_empty`, a day without data gives every field null instead (the entry of a day
    Garmin could not answer). Calories in kcal, heart rate in bpm, stress levels 0-100, time per stress level in minutes,
    body battery 0-100, intensity minutes as Garmin counts them.
    """
    raw = raw or {}
    entry = {
        "date": day,
        "steps": raw.get("totalSteps"),
        "total_kcal": raw.get("totalKilocalories"),
        "active_kcal": raw.get("activeKilocalories"),
        "bmr_kcal": raw.get("bmrKilocalories"),
        "resting_hr": raw.get("restingHeartRate"),
        "min_hr": raw.get("minHeartRate"),
        "max_hr": raw.get("maxHeartRate"),
        "avg_stress": _stress_level(raw.get("averageStressLevel")),
        "max_stress": _stress_level(raw.get("maxStressLevel")),
        "stress_minutes": {
            name: _minutes(raw.get(field)) for name, field in _STRESS_DURATIONS.items()
        },
        "body_battery_high": raw.get("bodyBatteryHighestValue"),
        "body_battery_low": raw.get("bodyBatteryLowestValue"),
        "body_battery_at_wake": raw.get("bodyBatteryAtWakeTime"),
        "moderate_intensity_min": raw.get("moderateIntensityMinutes"),
        "vigorous_intensity_min": raw.get("vigorousIntensityMinutes"),
    }
    return _unless_empty(entry, keep_empty)


def _local_time(epoch_ms: float | None) -> str | None:
    """Garmin's `*TimestampLocal` (local wall time encoded as epoch ms) as YYYY-MM-DD HH:MM:SS."""
    if epoch_ms is None:
        return None
    return datetime.fromtimestamp(epoch_ms / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S")


def sleep_night(
    raw: dict[str, Any] | None, day: str, *, keep_empty: bool = False
) -> dict[str, Any] | None:
    """Compact night from `get_sleep_data` (arrays dropped); None for a night without sleep.

    Garmin answers a night without sleep with an empty `dailySleepDTO` (no `sleepTimeSeconds`);
    then the top-level HRV and resting HR are ignored too. With `keep_empty`, such a night gives
    every field but `date` null instead of None.
    """
    raw = raw or {}
    dto = raw.get("dailySleepDTO") or {}
    if dto.get("sleepTimeSeconds") is None:
        raw, dto = {}, {}
    overall = (dto.get("sleepScores") or {}).get("overall") or {}
    entry = {
        "date": day,
        "start_local": _local_time(dto.get("sleepStartTimestampLocal")),
        "end_local": _local_time(dto.get("sleepEndTimestampLocal")),
        "total_min": _minutes(dto.get("sleepTimeSeconds")),
        "deep_min": _minutes(dto.get("deepSleepSeconds")),
        "light_min": _minutes(dto.get("lightSleepSeconds")),
        "rem_min": _minutes(dto.get("remSleepSeconds")),
        "awake_min": _minutes(dto.get("awakeSleepSeconds")),
        "awake_count": dto.get("awakeCount"),
        "score": overall.get("value"),
        "score_qualifier": overall.get("qualifierKey"),
        "avg_overnight_hrv": raw.get("avgOvernightHrv"),
        "resting_hr": raw.get("restingHeartRate"),
        "avg_sleep_stress": dto.get("avgSleepStress"),
        "avg_respiration": dto.get("averageRespirationValue"),
    }
    return _unless_empty(entry, keep_empty)


def hrv_night(
    raw: dict[str, Any] | None, day: str, *, keep_empty: bool = False
) -> dict[str, Any] | None:
    """Compact HRV night from `hrvSummary` of `get_hrv_data` (ms); None for a night without data
    (Garmin answers None), or every field but `date` null with `keep_empty`."""
    summary = (raw or {}).get("hrvSummary") or {}
    baseline = summary.get("baseline") or {}
    entry = {
        "date": day,
        "last_night_avg": summary.get("lastNightAvg"),
        "last_night_5min_high": summary.get("lastNight5MinHigh"),
        "weekly_avg": summary.get("weeklyAvg"),
        "status": summary.get("status"),
        "baseline_low": baseline.get("balancedLow"),
        "baseline_upper": baseline.get("balancedUpper"),
    }
    return _unless_empty(entry, keep_empty)


# Output factor name -> the prefix of Garmin's `<prefix>FactorPercent`/`<prefix>FactorFeedback`.
_READINESS_FACTORS = {
    "sleep_score": "sleepScore",
    "sleep_history": "sleepHistory",
    "recovery_time": "recoveryTime",
    "hrv": "hrv",
    "acute_load": "acwr",
    "stress_history": "stressHistory",
}


def training_readiness(
    raw: dict[str, Any] | None, day: str, *, keep_empty: bool = False
) -> dict[str, Any] | None:
    """Compact training readiness from one `get_training_readiness_range` entry; None for a day
    without data, or every field but `date` null with `keep_empty`.

    `computed_at` is Garmin's `timestampLocal` (local time of the calculation);
    `recoveryTime` is minutes (verified 12.12.2026). Device and profile ids are dropped.
    """
    raw = raw or {}
    entry = {
        "date": day,
        "computed_at": raw.get("timestampLocal"),
        "score": raw.get("score"),
        "level": raw.get("level"),
        "feedback_short": raw.get("feedbackShort"),
        "feedback_long": raw.get("feedbackLong"),
        "sleep_score": raw.get("sleepScore"),
        "recovery_time_min": raw.get("recoveryTime"),
        "recovery_time_change": raw.get("recoveryTimeChangePhrase"),
        "acute_load": raw.get("acuteLoad"),
        "hrv_weekly_avg": raw.get("hrvWeeklyAverage"),
        "valid_sleep": raw.get("validSleep"),
        "factors": {
            name: {
                "percent": raw.get(f"{prefix}FactorPercent"),
                "feedback": raw.get(f"{prefix}FactorFeedback"),
            }
            for name, prefix in _READINESS_FACTORS.items()
        },
    }
    return _unless_empty(entry, keep_empty)


def _primary_device_entry(device_map: Any) -> dict[str, Any]:
    """The entry of a map keyed by device id with `primaryTrainingDevice`, else the first."""
    entries = [v for v in (device_map or {}).values() if isinstance(v, dict)]
    primary = [e for e in entries if e.get("primaryTrainingDevice")]
    return (primary or entries or [{}])[0]


def _load_target(balance: dict[str, Any], name: str) -> dict[str, Any]:
    return {
        "load": balance.get(f"monthlyLoad{name}"),
        "target_min": balance.get(f"monthlyLoad{name}TargetMin"),
        "target_max": balance.get(f"monthlyLoad{name}TargetMax"),
    }


def training_status(
    raw: dict[str, Any] | None, day: str, *, keep_empty: bool = False
) -> dict[str, Any] | None:
    """Compact training status from `get_training_status`; None for a day without data, or every
    field but `date` null with `keep_empty`.

    Garmin keys the status and load-balance maps by device id: the primary training device's
    entry is used (else the first). `mostRecent*` is the latest record as of `day`, so
    `status_date`, `load_balance.date` and `vo2max.date` keep the day Garmin computed each part
    (earlier than `day` when the watch did not sync). The ids, `userId`, `recordedDevices` and heat/altitude
    acclimation never reach the output.
    """
    raw = raw or {}
    status = _primary_device_entry(
        (raw.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData")
    )
    load = status.get("acuteTrainingLoadDTO") or {}
    balance = _primary_device_entry(
        (raw.get("mostRecentTrainingLoadBalance") or {}).get("metricsTrainingLoadBalanceDTOMap")
    )
    vo2max = (raw.get("mostRecentVO2Max") or {}).get("generic") or {}
    entry = {
        "date": day,
        "status_date": status.get("calendarDate"),
        "status_code": status.get("trainingStatus"),
        "status": status.get("trainingStatusFeedbackPhrase"),
        "since": status.get("sinceDate"),
        "paused": status.get("trainingPaused"),
        "fitness_trend": status.get("fitnessTrend"),
        "load": {
            "acute": load.get("dailyTrainingLoadAcute"),
            "chronic": load.get("dailyTrainingLoadChronic"),
            "chronic_min": load.get("minTrainingLoadChronic"),
            "chronic_max": load.get("maxTrainingLoadChronic"),
            "acwr": load.get("dailyAcuteChronicWorkloadRatio"),
            "acwr_percent": load.get("acwrPercent"),
            "acwr_status": load.get("acwrStatus"),
        },
        "load_balance": {
            "date": balance.get("calendarDate"),
            "aerobic_low": _load_target(balance, "AerobicLow"),
            "aerobic_high": _load_target(balance, "AerobicHigh"),
            "anaerobic": _load_target(balance, "Anaerobic"),
            "feedback": balance.get("trainingBalanceFeedbackPhrase"),
        },
        "vo2max": {
            "value": vo2max.get("vo2MaxValue"),
            "precise": vo2max.get("vo2MaxPreciseValue"),
            "date": vo2max.get("calendarDate"),
        },
    }
    return _unless_empty(entry, keep_empty)


def _mass_kg(grams: float | None) -> float | None:
    """A body mass in grams to kg; Garmin's 0 (not measured) becomes None."""
    return grams_to_kg(grams) if grams else None


def body_composition(raw: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Measurements from `get_body_composition`'s `dateWeightList`, oldest first.

    Garmin's masses are grams (weight, muscleMass, boneMass); output is kg. Body fat and water
    are percentages. Ids and timestamps (`samplePk`, `timestampGMT`) are dropped.
    """
    items = (raw or {}).get("dateWeightList") or []
    items = sorted(items, key=lambda m: (m.get("calendarDate") or "", m.get("date") or 0))
    return [
        {
            "date": item.get("calendarDate"),
            "weight_kg": _mass_kg(item.get("weight")),
            "bmi": _round(item.get("bmi")),
            "body_fat_pct": _round(item.get("bodyFat")),
            "muscle_mass_kg": _mass_kg(item.get("muscleMass")),
            "bone_mass_kg": _mass_kg(item.get("boneMass")),
            "body_water_pct": _round(item.get("bodyWater")),
            "source": item.get("sourceType"),
        }
        for item in items
    ]
