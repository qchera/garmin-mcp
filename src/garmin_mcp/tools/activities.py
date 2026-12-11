"""Activity tools (read-only).

- list_activities: activities in a date range with compact fields.
- get_activity: one activity, including strength exercise sets.
- download_activity_fit: an activity's original .fit file, saved to GARMIN_FIT_DIR.
- exercise_history: one exercise's progression across strength sessions (list data only).
"""

import io
import logging
import os
import re
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Annotated, Any

from garminconnect import Garmin
from pydantic import Field

from garmin_mcp import auth, dates, shaping, tools
from garmin_mcp.tools import InvalidArgument, date_range

MAX_RANGE_DAYS = 92
MAX_LIMIT = 200
MAX_SEEN_EXERCISES = 20
DEFAULT_FIT_DIR = "~/Health/garmin-fit"
# A .fit of a long activity is a few MB; anything far bigger is not a real activity file.
MAX_FIT_BYTES = 64 * 1024 * 1024
# The Garmin parent type of strength_training; Garmin's server-side filter accepts only parent
# types (verified 11.12.2026: same strength activities as the unfiltered list, D7).
STRENGTH_PARENT_TYPE = "fitness_equipment"

logger = logging.getLogger(__name__)


def _activity_type_ids() -> dict[str, int] | None:
    """typeKey -> typeId from `get_activity_types` (the same for every account, rarely changes:
    cached for 24 hours by `auth.call`, policy STABLE).

    None when the list cannot be loaded (GarminNotFound, GarminUnavailable, an empty or
    non-list answer): the caller filters by exact typeKey. Errors and empty answers are not
    cached, so the next filtered call asks again. Rate-limit, auth and login errors propagate.
    """
    try:
        raw = auth.call("get_activity_types", cache=auth.STABLE)
    except (auth.GarminNotFound, auth.GarminUnavailable) as error:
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
    return ids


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
    start, end = date_range(start_date, end_date, MAX_RANGE_DAYS, default_end=dates.today())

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
        summary = shaping.activity_summary(
            auth.call("get_activity", str(activity_id), cache=auth.STABLE) or {}
        )
    except auth.GarminNotFound as error:
        raise auth.GarminNotFound(f"activity id {activity_id}") from error
    if shaping.is_strength(summary):
        try:
            sets = auth.call("get_activity_exercise_sets", activity_id, cache=auth.STABLE)
        except auth.GarminNotFound:
            # The activity exists; only its sets are missing. Return the summary without them.
            logger.warning("Garmin has no exercise sets for activity %s", activity_id)
            summary.update({"total_reps": None, "exercises": [], "sets": []})
        else:
            summary.update(shaping.strength_details(sets))
    return summary


def fit_dir() -> Path:
    """Where .fit files go: GARMIN_FIT_DIR (with `~` expanded), default ~/Health/garmin-fit."""
    return Path(os.environ.get("GARMIN_FIT_DIR") or DEFAULT_FIT_DIR).expanduser()


def _single_fit(archive: bytes, activity_id: int) -> bytes:
    """The bytes of the only .fit member of Garmin's ORIGINAL zip.

    Member names are only used to pick `.fit` members, never as paths, so a name such as
    `../../x.fit` cannot place a file anywhere.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            members = [
                info
                for info in zipped.infolist()
                if not info.is_dir() and info.filename.lower().endswith(".fit")
            ]
            if len(members) != 1:
                found = "no .fit file" if not members else f"{len(members)} .fit files"
                raise InvalidArgument(
                    f"Garmin's original file for activity id {activity_id} has {found}; "
                    "expected exactly one."
                )
            with zipped.open(members[0]) as member:
                data = member.read(MAX_FIT_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError):
        raise InvalidArgument(
            f"Garmin's original file for activity id {activity_id} is not a zip archive."
        ) from None
    if len(data) > MAX_FIT_BYTES:
        raise InvalidArgument(f"The .fit file of activity id {activity_id} is too large.")
    return data


def download_activity_fit(activity_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Save an activity's original .fit as <GARMIN_FIT_DIR>/<activity_id>.fit; path and size.

    Downloads Garmin's ORIGINAL zip and writes only its single .fit member (via a temporary file
    in the same directory, then an atomic replace; an existing file is overwritten). Nothing is
    created when Garmin fails or the zip is unusable.
    """
    try:
        archive = auth.call(
            "download_activity",
            str(activity_id),
            Garmin.ActivityDownloadFormat.ORIGINAL,
            cache=False,  # a large binary, written to disk once anyway
        )
    except auth.GarminNotFound as error:
        raise auth.GarminNotFound(f"activity id {activity_id}") from error
    data = _single_fit(archive or b"", activity_id)

    directory = fit_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{activity_id}.fit"
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=f".{activity_id}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return {"path": str(path), "size_bytes": len(data)}


def _exercise_key(value: Any) -> str:
    """Case-, space- and underscore-insensitive form of an exercise name or category."""
    return re.sub(r"[\s_-]+", "_", str(value or "").strip().lower()).strip("_")


def exercise_history(exercise: str, start_date: str, end_date: str | None = None) -> dict[str, Any]:
    """One exercise across strength sessions, oldest first, from `get_activities_by_date` only.

    `exercise` matches an entry's `subCategory` (e.g. INCLINE_DUMBBELL_BENCH_PRESS) or its
    `category` (e.g. BENCH_PRESS, which then returns every bench press variant, one row each),
    ignoring case and with spaces allowed for underscores. No per-activity calls: the numbers
    are Garmin's `summarizedExerciseSets` (they include any sets Garmin did not tag as warm-up).
    Garmin filters by the parent type `fitness_equipment` (it refuses the sub type
    `strength_training`, D7); every activity in that list whose sets match counts (HIIT too).
    """
    query = _exercise_key(exercise)
    if not query:
        raise InvalidArgument(
            "exercise must name an exercise, e.g. 'incline_dumbbell_bench_press'."
        )
    start, end = date_range(
        start_date, end_date, tools.MAX_YEAR_RANGE_DAYS, default_end=dates.today()
    )

    raw = (
        auth.call(
            "get_activities_by_date",
            start.isoformat(),
            end.isoformat(),
            activitytype=STRENGTH_PARENT_TYPE,
        )
        or []
    )
    sessions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in sorted(raw, key=lambda a: a.get("startTimeLocal") or ""):
        for entry in item.get("summarizedExerciseSets") or []:
            category, name = entry.get("category"), entry.get("subCategory")
            key = name or category
            if key:
                seen.add(key)
            if query not in (_exercise_key(name), _exercise_key(category)):
                continue
            sessions.append(
                {
                    "date": (item.get("startTimeLocal") or "")[:10] or None,
                    "activity_id": item.get("activityId"),
                    "activity_name": item.get("activityName"),
                    **shaping.exercise_row(
                        category,
                        key,
                        entry.get("sets"),
                        entry.get("reps"),
                        entry.get("volume"),
                        entry.get("maxWeight"),
                    ),
                }
            )

    if not sessions:
        period = f"between {start.isoformat()} and {end.isoformat()}"
        if not seen:
            raise InvalidArgument(f"No strength exercises recorded {period}.")
        listed = sorted(seen)
        more = ""
        if len(listed) > MAX_SEEN_EXERCISES:
            more = f" (first {MAX_SEEN_EXERCISES} of {len(listed)})"
        raise InvalidArgument(
            f"No sets of {exercise!r} {period}. "
            f"Exercises recorded{more}: {', '.join(listed[:MAX_SEEN_EXERCISES])}."
        )
    return {"exercise": exercise, "count": len(sessions), "sessions": sessions}
