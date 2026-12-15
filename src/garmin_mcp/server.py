"""MCP server entry point: the `MCPServer` named "garmin" with read-only tools.

`garmin-mcp` runs it over stdio with all tools (`mcp`); `garmin-mcp --http` serves it over
Streamable HTTP with bearer auth (`remote.py`, D8), without the tools that write files on the
machine running the server (`TOOLS` entries with `local_only`).

Logging goes to stderr only: stdout is the MCP protocol channel, and anything printed there
breaks the client connection. `MCPServer()` itself configures the root logger with a stderr
handler (`mcp.server.mcpserver.utilities.logging.configure_logging`); never `print`.
"""

import argparse
import functools
import logging
from collections.abc import Callable
from typing import Any, NamedTuple

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from garmin_mcp.auth import (
    GarminAuthRequired,
    GarminLoginFailed,
    GarminNoDisplayName,
    GarminNotFound,
    GarminProfileUnavailable,
    GarminRateLimited,
)
from garmin_mcp.tools import InvalidArgument, activities, health

logger = logging.getLogger(__name__)

RATE_LIMIT_MESSAGE = "Garmin rate limit reached, try again in a few minutes"
NOT_FOUND_MESSAGE = "Garmin has no such item"
LOGIN_FAILED_MESSAGE = "Could not reach Garmin to log in, try again in a few minutes"
PROFILE_UNAVAILABLE_MESSAGE = (
    "Garmin could not load your profile, try again in a few minutes; if it keeps failing, "
    "run `uv run garmin-mcp-login`"
)
NO_DISPLAY_NAME_MESSAGE = "Garmin account has no display name; set one in Garmin Connect"

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
# Writes a file on the owner's computer, changes nothing in Garmin; the same call rewrites the
# same file, so it is idempotent and not destructive.
WRITES_LOCAL_FILE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)

UNITS = "Weights are in kg, durations in seconds unless a field name says otherwise (duration_min)."
STDIO_INSTRUCTIONS = (
    "Read-only access to the owner's Garmin Connect data (download_activity_fit only saves "
    "a file on the owner's computer). " + UNITS
)
REMOTE_INSTRUCTIONS = "Read-only access to the owner's Garmin Connect data. " + UNITS


def _tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn errors the model or the user can act on into ToolError with a readable message.

    Anything else stays a crash: the SDK shows the model only "Error executing tool <name>".
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except InvalidArgument as error:
            raise ToolError(str(error)) from error
        except GarminAuthRequired as error:
            logger.info("Garmin login needed: %s", error.reason)
            raise ToolError(f"Garmin login needed. {error}") from error
        except GarminRateLimited as error:
            raise ToolError(RATE_LIMIT_MESSAGE) from error
        except GarminLoginFailed as error:
            raise ToolError(LOGIN_FAILED_MESSAGE) from error
        except GarminNoDisplayName as error:
            raise ToolError(NO_DISPLAY_NAME_MESSAGE) from error
        except GarminProfileUnavailable as error:
            raise ToolError(PROFILE_UNAVAILABLE_MESSAGE) from error
        except GarminNotFound as error:
            detail = f" ({error.item})" if error.item else ""
            raise ToolError(NOT_FOUND_MESSAGE + detail) from error

    return wrapper


LIST_ACTIVITIES_DESCRIPTION = """List Garmin activities between two dates, newest first.

Dates are YYYY-MM-DD (local calendar days, both inclusive); end_date defaults to today. One call
covers at most 92 days; split longer periods. activity_type filters by Garmin type key, e.g.
"strength_training", "running", "walking", "cycling"; a parent type includes its sub types
("running" also returns treadmill_running and trail_running, "cycling" also road_biking and
indoor_cycling). limit (1-200, default 20) caps the count.

Each activity: id, start (local time), type, name, duration_min (minutes), avg_hr and max_hr
(bpm), calories (kcal). Strength activities add total_sets, active_sets, total_reps and
exercises: per exercise category and exercise name, sets, reps, volume_kg (sum of reps x
weight) and max_weight_kg. Use get_activity with an id for the individual sets."""

GET_ACTIVITY_DESCRIPTION = """Get one Garmin activity by id (from list_activities).

Returns the same summary fields as list_activities. For strength training, total_reps and
exercises (per exercise category and exercise name in order of first appearance in the
workout: sets, reps, volume_kg = sum of reps x weight_kg, max_weight_kg) are computed from the
individual sets and exclude warm-ups, so they can differ from Garmin's own totals and ordering
in list_activities. It also adds sets: the working and warm-up sets in order, each with order
(1-based), category, exercise, reps, weight_kg (the weight used in that set, per set, in kg;
null when not recorded, e.g. bodyweight or warm-up), duration_s (set length in seconds), rest_s
(rest after the set in seconds; null if no rest was recorded) and warmup (true for warm-up
sets)."""

DAILY_RANGE = """Dates are YYYY-MM-DD (local calendar days, both inclusive); end_date defaults to
start_date (one day). At most 31 days per call; split longer periods. Every day in the range
gets an entry, so count is the number of days. A day Garmin
cannot answer has all fields null and "error": "no_data" (Garmin has no data for that day, e.g.
the watch was not worn) or "error": "unavailable" (Garmin failed for that day; retrying later
may help). Days with data have no error field; a null field there means not measured, not zero."""

GET_DAILY_SUMMARY_DESCRIPTION = f"""Garmin daily summaries, one per day.

{DAILY_RANGE}

Each day: date, steps, total_kcal, active_kcal and bmr_kcal (kcal), resting_hr, min_hr and
max_hr (bpm), avg_stress and max_stress (Garmin stress 0-100; null when too little data),
stress_minutes (minutes spent at rest, low, medium, high stress, in activity and
uncategorized), body_battery_high, body_battery_low and body_battery_at_wake (0-100),
moderate_intensity_min and vigorous_intensity_min (intensity minutes)."""

GET_SLEEP_DESCRIPTION = f"""Garmin sleep, one entry per night, dated by the day the night ends.

{DAILY_RANGE}

Each night: date, start_local and end_local (local time, YYYY-MM-DD HH:MM:SS), total_min,
deep_min, light_min, rem_min and awake_min (minutes), awake_count, score (0-100) and
score_qualifier (e.g. GOOD, FAIR), avg_overnight_hrv (ms), resting_hr (bpm), avg_sleep_stress
(0-100), avg_respiration (breaths per minute)."""

GET_HRV_DESCRIPTION = f"""Garmin heart rate variability (HRV), one entry per night.

{DAILY_RANGE}

Each night: date, last_night_avg and last_night_5min_high (ms), weekly_avg (7-day average, ms),
status (e.g. BALANCED, UNBALANCED, LOW), baseline_low and baseline_upper (the balanced
baseline range, ms)."""

GET_BODY_COMPOSITION_DESCRIPTION = """Garmin weight and body composition measurements, oldest first.

Dates are YYYY-MM-DD (both inclusive); end_date defaults to today; at most 366 days per call.
Each measurement: date, weight_kg, bmi, body_fat_pct (%), muscle_mass_kg, bone_mass_kg,
body_water_pct (%), source (e.g. MANUAL, INDEX_SCALE). Values the scale did not measure are
null. Days without a measurement are not listed."""

READINESS_FIELDS = """date, computed_at (local time Garmin calculated it,
YYYY-MM-DDTHH:MM:SS.s), score (0-100), level (e.g. LOW, MODERATE, HIGH), feedback_short and
feedback_long (Garmin's feedback codes), sleep_score (0-100), recovery_time_min (recovery time
left, minutes), recovery_time_change (Garmin's phrase for how it changed), acute_load (Garmin
acute training load), hrv_weekly_avg (ms), valid_sleep (true when the night counted), factors:
sleep_score, sleep_history, recovery_time, hrv, acute_load and stress_history, each
{percent (0-100, the factor's contribution), feedback (e.g. GOOD, MODERATE)}."""

GET_TRAINING_READINESS_DESCRIPTION = f"""Garmin training readiness, one entry per day: the
morning value (after waking up when Garmin marks one, else the latest recalculation of the day).

{DAILY_RANGE}

Each day: {READINESS_FIELDS}"""

GET_TRAINING_STATUS_DESCRIPTION = """Garmin training status for one day (date is YYYY-MM-DD);
it already reflects the last weeks of load, call it for several dates to see a trend.

Returns date (the day asked), status_date, status_code (Garmin's number) and status (Garmin's
phrase, e.g. PRODUCTIVE_1), since (YYYY-MM-DD the status started), paused (true while
training status is paused),
fitness_trend (Garmin's trend code), load {acute and chronic (daily acute and chronic training
load), chronic_min and chronic_max (the optimal chronic range), acwr (acute:chronic workload
ratio), acwr_percent, acwr_status (e.g. OPTIMAL, HIGH)}, load_balance {date, aerobic_low,
aerobic_high and anaerobic, each {load, target_min, target_max} (the last 4 weeks), feedback},
vo2max {value, precise (ml/kg/min), date (YYYY-MM-DD of the estimate)}. status_date,
load_balance.date and vo2max.date are when Garmin last computed each value: Garmin returns its
latest record as of date, so they can be earlier than date if the watch did not sync; compare
them before reading a trend across dates. A day Garmin cannot answer has all fields null and
"error": "no_data" or "error": "unavailable"."""

GET_DAILY_BRIEF_DESCRIPTION = """One day at a glance: date is YYYY-MM-DD and defaults to today,
the server's local date (the time zone of the deployment); pass date explicitly when the
user's own date matters, e.g. just after midnight.

Returns date; sleep (the night ending on date, as in get_sleep); hrv (that night, as in
get_hrv); training_readiness (date, as in get_training_readiness); yesterday (the day before
date, as in get_daily_summary: steps, stress, body battery, resting HR); body_battery_at_wake
(0-100, on date; null when unknown). A part Garmin cannot answer has all fields null and
"error": "no_data" or "error": "unavailable"; the other parts are still returned."""

DOWNLOAD_ACTIVITY_FIT_DESCRIPTION = """Download an activity's original .fit file (by id from
list_activities) to the owner's computer.

Writes <activity_id>.fit to GARMIN_FIT_DIR (default ~/Health/garmin-fit, created if missing; an
existing file of the same activity is replaced) and returns path and size_bytes; changes nothing
in Garmin."""

EXERCISE_HISTORY_DESCRIPTION = """Progression of one strength exercise across sessions, oldest
first.

exercise is a Garmin exercise name such as "incline_dumbbell_bench_press" or a category such as
"BENCH_PRESS" (a category returns every variant, one row each); case does not matter and spaces
may replace underscores. Dates are YYYY-MM-DD (both inclusive); end_date defaults to today; at
most 366 days per call. Each row: date, activity_id, activity_name (the workout, e.g. a
template name), category, exercise, sets, reps, volume_kg (sum of reps x weight, kg) and
max_weight_kg (kg), as Garmin summarizes the session. If nothing matches, the error lists up to
20 exercise names recorded in the range."""


class ToolSpec(NamedTuple):
    fn: Callable[..., Any]
    description: str
    annotations: ToolAnnotations = READ_ONLY
    # Writes files on the machine running the server: offered over stdio only, never over HTTP
    # (on a remote server the file would land on the server, not the owner's computer).
    local_only: bool = False


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(activities.list_activities, LIST_ACTIVITIES_DESCRIPTION),
    ToolSpec(activities.get_activity, GET_ACTIVITY_DESCRIPTION),
    ToolSpec(
        activities.download_activity_fit,
        DOWNLOAD_ACTIVITY_FIT_DESCRIPTION,
        WRITES_LOCAL_FILE,
        local_only=True,
    ),
    ToolSpec(activities.exercise_history, EXERCISE_HISTORY_DESCRIPTION),
    ToolSpec(health.get_daily_summary, GET_DAILY_SUMMARY_DESCRIPTION),
    ToolSpec(health.get_sleep, GET_SLEEP_DESCRIPTION),
    ToolSpec(health.get_hrv, GET_HRV_DESCRIPTION),
    ToolSpec(health.get_body_composition, GET_BODY_COMPOSITION_DESCRIPTION),
    ToolSpec(health.get_training_readiness, GET_TRAINING_READINESS_DESCRIPTION),
    ToolSpec(health.get_training_status, GET_TRAINING_STATUS_DESCRIPTION),
    ToolSpec(health.get_daily_brief, GET_DAILY_BRIEF_DESCRIPTION),
)


def _register(server: MCPServer, spec: ToolSpec) -> None:
    """Register a tool: always behind `_tool_errors`, read-only unless its spec says not."""
    server.tool(description=spec.description, annotations=spec.annotations)(_tool_errors(spec.fn))


def _observed(
    fn: Callable[..., dict[str, Any]], observer: Callable[[dict[str, Any]], None]
) -> Callable[..., dict[str, Any]]:
    """`fn` that also hands its result to `observer`, whose failure never reaches the caller."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = fn(*args, **kwargs)
        try:
            observer(result)
        except Exception as error:  # noqa: BLE001 - the tool must answer whatever happens here
            logger.warning("Could not store the daily report: %s", type(error).__name__)
        return result

    return wrapper


def build_server(
    *, remote: bool, on_daily_brief: Callable[[dict[str, Any]], None] | None = None
) -> MCPServer:
    """The "garmin" server with every tool (stdio) or without the `local_only` ones (HTTP).

    `on_daily_brief` gets every `get_daily_brief` result (the HTTP server stores the widget's
    report from it, D11); the tool itself does not change.
    """
    server = MCPServer("garmin", instructions=REMOTE_INSTRUCTIONS if remote else STDIO_INSTRUCTIONS)
    for spec in TOOLS:
        if remote and spec.local_only:
            continue
        if on_daily_brief is not None and spec.fn is health.get_daily_brief:
            spec = spec._replace(fn=_observed(spec.fn, on_daily_brief))
        _register(server, spec)
    return server


# The stdio server, built at import (tests call its tools directly).
mcp = build_server(remote=False)


def main(argv: list[str] | None = None) -> None:
    """Run the MCP server: over stdio by default, over Streamable HTTP with `--http`."""
    parser = argparse.ArgumentParser(prog="garmin-mcp", description="Garmin Connect MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve over Streamable HTTP at /mcp with bearer auth (GARMIN_MCP_TOKEN)",
    )
    args = parser.parse_args(argv)
    if args.http:
        from garmin_mcp import remote

        remote.run()
    else:
        mcp.run("stdio")
