"""Checks of the Docker deploy files (plain text: no YAML parser is installed)."""

import re
from pathlib import Path

COMPOSE = Path(__file__).parent.parent / "deploy" / "docker" / "compose.yaml"


def service_block(text: str, name: str) -> str:
    """The lines of one service under `services:`, up to the next service or top-level key."""
    match = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\s*\n)*)", text, re.MULTILINE)
    assert match, f"no service {name!r} in {COMPOSE}"
    return match.group(1)


def environment_block(service: str) -> str:
    match = re.search(r"^    environment:\n((?:      .*\n|\s*\n)*)", service, re.MULTILINE)
    assert match, "the service has no environment:"
    return match.group(1)


def test_garmin_mcp_service_runs_in_the_owners_time_zone():
    """dates.today() is the server's local date (brief default, cache finality, future days);
    without TZ the container is UTC, and at 01:30 Kyiv time the brief showed the night before
    last (PR #1 review round 2)."""
    env = environment_block(service_block(COMPOSE.read_text(), "garmin-mcp"))

    assert re.search(r"^      TZ: \"?Europe/Kyiv\"?\s*$", env, re.MULTILINE), env
