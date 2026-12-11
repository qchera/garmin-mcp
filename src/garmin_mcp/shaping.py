"""Shaping of raw Garmin JSON into compact tool output.

Pure functions: they pick known fields by name (an allow-list), so personal fields such as
`ownerFullName`, `ownerDisplayName` or `ownerProfileImageUrl*` and any field Garmin adds later
never reach tool output. Garmin reports weights and volume in grams; output is in kg.
"""

from itertools import pairwise
from typing import Any

STRENGTH_TYPE_KEY = "strength_training"
WARM_UP_CATEGORY = "WARM_UP"


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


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


def _exercise(
    category: Any, name: Any, sets: Any, reps: Any, volume_g: float | None, max_weight_g: Any
) -> dict[str, Any]:
    """One per-exercise summary entry, the same shape for both sources."""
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
    duration_s = flat.get("duration")
    summary: dict[str, Any] = {
        "id": flat.get("activityId"),
        "start": flat.get("startTimeLocal"),
        "type": (flat.get("activityType") or {}).get("typeKey"),
        "name": flat.get("activityName"),
        "duration_min": _round(None if duration_s is None else duration_s / 60),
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
            _exercise(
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
        _exercise(
            category, name, item["sets"], item["reps"], item["volume_g"], item["max_weight_g"]
        )
        for (category, name), item in totals.items()
    ]
    return {
        "total_reps": sum(item["reps"] for item in exercises),
        "exercises": exercises,
        "sets": sets,
    }
