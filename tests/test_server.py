"""MCP server wiring: registered tools, annotations and error mapping (no network)."""

import asyncio
from pathlib import Path

import pytest
from conftest import FakeGarmin, write_token_file
from garminconnect import GarminConnectNotFoundError
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from garmin_mcp import auth, server


def list_tools():
    return asyncio.run(server.mcp.list_tools())


def test_server_name():
    assert server.mcp.name == "garmin"


def test_registers_exactly_the_known_tools():
    assert sorted(t.name for t in list_tools()) == [
        "download_activity_fit",
        "exercise_history",
        "get_activity",
        "get_body_composition",
        "get_daily_brief",
        "get_daily_summary",
        "get_hrv",
        "get_sleep",
        "get_training_readiness",
        "get_training_status",
        "list_activities",
    ]


# Tools that change something outside Garmin; every other tool is read-only.
WRITES_LOCALLY = {"download_activity_fit"}


def test_every_tool_but_local_writers_is_read_only_and_described():
    for tool in list_tools():
        assert tool.annotations is not None
        assert tool.description
        if tool.name not in WRITES_LOCALLY:
            assert tool.annotations.read_only_hint is True, tool.name
            assert tool.annotations.open_world_hint is True, tool.name


def test_download_activity_fit_is_annotated_as_a_local_write():
    tool = {t.name: t for t in list_tools()}["download_activity_fit"]

    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True
    assert tool.annotations.open_world_hint is True
    text = " ".join(tool.description.split()).lower()  # line breaks and case do not matter
    assert "writes <activity_id>.fit to garmin_fit_dir" in text
    assert "changes nothing in garmin" in text


def test_per_day_descriptions_explain_error_markers():
    descriptions = {t.name: t.description for t in list_tools()}
    for name in ("get_daily_summary", "get_sleep", "get_hrv", "get_training_readiness"):
        assert '"no_data"' in descriptions[name]
        assert '"unavailable"' in descriptions[name]


def test_descriptions_mention_units():
    descriptions = {t.name: t.description for t in list_tools()}
    assert "kg" in descriptions["get_activity"]
    assert "seconds" in descriptions["get_activity"]
    assert "per set" in descriptions["get_activity"]
    assert "YYYY-MM-DD" in descriptions["list_activities"]
    assert "sub types" in descriptions["list_activities"]
    assert "31 days" in descriptions["get_daily_summary"]
    assert "minutes" in descriptions["get_daily_summary"]
    assert "minutes" in descriptions["get_sleep"]
    assert "ms" in descriptions["get_hrv"]
    assert "kg" in descriptions["get_body_composition"]
    assert "366 days" in descriptions["get_body_composition"]
    assert "GARMIN_FIT_DIR" in descriptions["download_activity_fit"]
    assert "kg" in descriptions["exercise_history"]
    assert "366 days" in descriptions["exercise_history"]


NEW_D10_TOOLS = ("get_training_readiness", "get_training_status", "get_daily_brief")


def test_d10_tools_are_read_only_and_offered_over_http():
    """D10: the three new tools only read, so they are not `local_only`."""
    local = {spec.fn.__name__ for spec in server.TOOLS if spec.local_only}
    tools = {t.name: t for t in list_tools()}
    for name in NEW_D10_TOOLS:
        assert tools[name].annotations.read_only_hint is True, name
        assert name not in local


def test_d10_descriptions_mention_units_and_limits():
    descriptions = {t.name: t.description for t in list_tools()}
    assert "31 days" in descriptions["get_training_readiness"]
    assert "minutes" in descriptions["get_training_readiness"]  # recovery_time_min
    assert "YYYY-MM-DD" in descriptions["get_training_status"]
    assert "YYYY-MM-DD" in descriptions["get_daily_brief"]


def test_list_activities_schema():
    schema = {t.name: t.input_schema for t in list_tools()}["list_activities"]
    assert schema["required"] == ["start_date"]
    assert set(schema["properties"]) == {"start_date", "end_date", "activity_type", "limit"}
    limit = schema["properties"]["limit"]
    assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, 200, 20)


def test_get_activity_schema_bounds_id():
    schema = {t.name: t.input_schema for t in list_tools()}["get_activity"]
    assert schema["properties"]["activity_id"]["minimum"] == 1


# Valid arguments for every registered tool: a new tool must be added here, so it is checked
# for the error mapping below (a tool registered without `_tool_errors` fails that test).
VALID_ARGUMENTS = {
    "list_activities": {"start_date": "2026-01-01", "end_date": "2026-01-31"},
    "get_activity": {"activity_id": 1},
    "get_daily_summary": {"start_date": "2026-01-01"},
    "get_sleep": {"start_date": "2026-01-01"},
    "get_hrv": {"start_date": "2026-01-01"},
    "get_body_composition": {"start_date": "2026-01-01", "end_date": "2026-01-31"},
    "download_activity_fit": {"activity_id": 1},
    "exercise_history": {"exercise": "bench_press", "start_date": "2026-01-01"},
    "get_training_readiness": {"start_date": "2026-01-01"},
    "get_training_status": {"date": "2026-01-01"},
    "get_daily_brief": {"date": "2026-01-01"},
}


def test_valid_arguments_cover_every_tool():
    assert sorted(VALID_ARGUMENTS) == sorted(t.name for t in list_tools())


@pytest.mark.parametrize("name", sorted(VALID_ARGUMENTS))
def test_every_tool_maps_auth_required_to_tool_error(monkeypatch, name):
    def needs_login(*args, **kwargs):
        raise auth.GarminAuthRequired("No saved Garmin tokens.")

    monkeypatch.setattr(auth, "call", needs_login)

    with pytest.raises(ToolError, match="garmin-mcp-login") as caught:
        asyncio.run(server.mcp.call_tool(name, VALID_ARGUMENTS[name]))
    assert not isinstance(caught.value, UnexpectedToolError)


def test_server_does_not_depend_on_garminconnect():
    """Library errors are translated in auth.call; server.py maps only domain errors."""
    assert "garminconnect" not in Path(server.__file__).read_text()


def test_rate_limit_becomes_tool_error(monkeypatch):
    def rate_limited(*args, **kwargs):
        raise auth.GarminRateLimited("HTTP 429 with raw details")

    monkeypatch.setattr(auth, "call", rate_limited)

    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("get_activity", {"activity_id": 1}))
    assert not isinstance(caught.value, UnexpectedToolError)
    message = str(caught.value)
    assert message.endswith("Garmin rate limit reached, try again in a few minutes")
    assert "429" not in message  # the fixed text, not Garmin's raw error


def test_invalid_argument_becomes_tool_error():
    with pytest.raises(ToolError, match="YYYY-MM-DD") as caught:
        asyncio.run(server.mcp.call_tool("list_activities", {"start_date": "01/02/2026"}))
    assert not isinstance(caught.value, UnexpectedToolError)


def test_call_tool_returns_shaped_json(monkeypatch):
    raw = {
        "activityId": 3,
        "activityTypeDTO": {"typeKey": "running"},
        "summaryDTO": {"duration": 600.0},
        "ownerFullName": "Test Person",
    }
    monkeypatch.setattr(auth, "call", lambda fn, /, *a, **k: raw)

    result = asyncio.run(server.mcp.call_tool("get_activity", {"activity_id": 3}))

    assert not result.is_error
    assert result.structured_content["duration_min"] == 10.0
    assert "Test Person" not in str(result.content)


# F1: Garmin's 404 for a missing or foreign activity id goes through the real auth.call.
def test_garmin_not_found_becomes_readable_tool_error(token_dir, monkeypatch):
    write_token_file(str(token_dir), "{}")

    def get_activity(self, activity_id):
        raise GarminConnectNotFoundError("404 https://connect.garmin.com/raw-url")

    monkeypatch.setattr(FakeGarmin, "get_activity", get_activity, raising=False)

    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("get_activity", {"activity_id": 123}))

    assert not isinstance(caught.value, UnexpectedToolError)
    message = str(caught.value)
    assert message.endswith("Garmin has no such item (activity id 123)")
    assert "raw-url" not in message


def test_not_found_without_context_is_generic(monkeypatch):
    def not_found(*args, **kwargs):
        raise auth.GarminNotFound()

    monkeypatch.setattr(auth, "call", not_found)

    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("list_activities", VALID_ARGUMENTS["list_activities"]))
    assert not isinstance(caught.value, UnexpectedToolError)
    assert str(caught.value).endswith("Garmin has no such item")
