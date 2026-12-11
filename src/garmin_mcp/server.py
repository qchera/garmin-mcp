"""MCP server entry point: the `MCPServer` named "garmin" with read-only tools, run over stdio.

Logging goes to stderr only: stdout is the MCP protocol channel, and anything printed there
breaks the client connection. `MCPServer()` itself configures the root logger with a stderr
handler (`mcp.server.mcpserver.utilities.logging.configure_logging`); never `print`.
"""

import functools
import logging
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from garmin_mcp.auth import GarminAuthRequired, GarminNotFound, GarminRateLimited
from garmin_mcp.tools import InvalidArgument, activities

logger = logging.getLogger(__name__)

RATE_LIMIT_MESSAGE = "Garmin rate limit reached, try again in a few minutes"
NOT_FOUND_MESSAGE = "Garmin has no such item"

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

mcp = MCPServer(
    "garmin",
    instructions=(
        "Read-only access to the owner's Garmin Connect data. Weights are in kg, durations in "
        "seconds unless a field name says otherwise (duration_min)."
    ),
)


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


def _register(fn: Callable[..., Any], description: str) -> None:
    """Register a tool: always read-only and always behind `_tool_errors`."""
    mcp.tool(description=description, annotations=READ_ONLY)(_tool_errors(fn))


_register(activities.list_activities, LIST_ACTIVITIES_DESCRIPTION)
_register(activities.get_activity, GET_ACTIVITY_DESCRIPTION)


def main() -> None:
    """Run the MCP server over stdio."""
    mcp.run("stdio")
