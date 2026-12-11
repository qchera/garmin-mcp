"""Activity tools (read-only).

- list_activities: activities in a date range with compact fields.
- get_activity: one activity, including strength exercise sets.

Planned: download_activity_fit (an activity's original .fit file to GARMIN_FIT_DIR).
"""

import logging
from datetime import date, datetime
from typing import Annotated, Any

from garminconnect import GarminConnectConnectionError
from pydantic import Field

from garmin_mcp import auth, shaping
from garmin_mcp.tools import InvalidArgument

MAX_RANGE_DAYS = 92
MAX_LIMIT = 200

logger = logging.getLogger(__name__)


# typeKey -> typeId of every Garmin activity type, fetched once per process on the first
# filtered call (the list is the same for every account and rarely changes).
_type_ids: dict[str, int] | None = None


def _activity_type_ids() -> dict[str, int] | None:
    """typeKey -> typeId from `get_activity_types`, cached for the process lifetime.

    None when the list cannot be loaded (404, connection error, empty or non-list answer):
    nothing is cached and the caller filters by exact typeKey. Rate-limit and auth errors
    propagate.
    """
    global _type_ids
    if _type_ids is None:
        try:
            raw = auth.call("get_activity_types")
        except (auth.GarminNotFound, GarminConnectConnectionError) as error:
            logger.warning("Could not load Garmin activity types: %s", type(error).__name__)
            return None
        ids = {
            item["typeKey"]: item["typeId"]
            for item in (raw if isinstance(raw, list) else [])
            if isinstance(item, dict) and item.get("typeKey") and item.get("typeId") is not None
        }
        if not ids:
            logger.warning("Garmin returned no usable activity types")
            return None
        _type_ids = ids
    return _type_ids


def _today() -> date:
    return date.today()


def _parse_date(value: str, name: str) -> date:
    try:
        if len(value) != 10:
            raise ValueError
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise InvalidArgument(
            f"{name} must be a valid date in YYYY-MM-DD format, got {value!r}."
        ) from None


def list_activities(
    start_date: str,
    end_date: str | None = None,
    activity_type: str | None = None,
    limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = 20,
) -> dict[str, Any]:
    """Activities from start_date to end_date (inclusive), newest first.

    The type filter runs here, not in Garmin: Garmin answers HTTP 400 for sub types such as
    `strength_training`. An activity matches when its `typeKey` is the requested key or its
    `parentTypeId` is the requested type's id (so "running" includes treadmill_running); the
    ids come from `get_activity_types`, fetched only when filtering; when that list cannot be
    loaded, only the exact typeKey matches. `limit` bounds are checked
    by the MCP SDK from the annotation (they appear in the input schema).
    """
    start = _parse_date(start_date, "start_date")
    end = _today() if end_date is None else _parse_date(end_date, "end_date")
    if end < start:
        raise InvalidArgument("end_date must be on or after start_date.")
    days = (end - start).days + 1
    if days > MAX_RANGE_DAYS:
        raise InvalidArgument(
            f"The date range is {days} days; at most {MAX_RANGE_DAYS} days per call. "
            "Split it into shorter ranges."
        )

    type_id = None
    if activity_type:
        type_ids = _activity_type_ids()
        # Without the type map, fall back to exact typeKey matching (no sub types, no check).
        type_id = None if type_ids is None else type_ids.get(activity_type)
        if type_ids is not None and type_id is None:
            raise InvalidArgument(
                f"unknown activity_type {activity_type!r}; use a Garmin type key such as "
                "'running', 'cycling' or 'strength_training'."
            )

    raw = auth.call("get_activities_by_date", start.isoformat(), end.isoformat()) or []
    summaries = []
    for item in raw:
        summary = shaping.activity_summary(item)
        if activity_type and not _matches_type(item, activity_type, type_id):
            continue
        if shaping.is_strength(summary):
            summary.update(shaping.summarized_strength(item))
        summaries.append(summary)
        if len(summaries) == limit:
            break
    return {"count": len(summaries), "activities": summaries}


def _matches_type(item: dict[str, Any], type_key: str, type_id: int | None) -> bool:
    """Whether a list item is of the requested type or one of its sub types."""
    activity_type = item.get("activityType") or {}
    return activity_type.get("typeKey") == type_key or (
        type_id is not None and activity_type.get("parentTypeId") == type_id
    )


def get_activity(activity_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """One activity's summary; strength activities also get their exercise sets.

    Garmin's `get_activity` has no `summarizedExerciseSets` or `totalReps` (checked on the real
    account), so for strength the reps and per-exercise summary come from the sets.
    """
    try:
        summary = shaping.activity_summary(auth.call("get_activity", str(activity_id)) or {})
    except auth.GarminNotFound as error:
        raise auth.GarminNotFound(f"activity id {activity_id}") from error
    if shaping.is_strength(summary):
        try:
            sets = auth.call("get_activity_exercise_sets", activity_id)
        except auth.GarminNotFound:
            # The activity exists; only its sets are missing. Return the summary without them.
            logger.warning("Garmin has no exercise sets for activity %s", activity_id)
            summary.update({"total_reps": None, "exercises": [], "sets": []})
        else:
            summary.update(shaping.strength_details(sets))
    return summary
