"""Checks of the Docker deploy files (plain text: no YAML parser is installed)."""

import re
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("name", ["tailscale", "garmin-mcp"])
def test_service_logs_are_capped(name):
    """Docker's default json-file driver has no size limit, and internet scanners hit the
    Funnel URL every day (each request is a 401 line in garmin-mcp's log), so on a VPS that
    also runs the production site the logs would grow without bound. 3 files x 10 MB caps
    each container at ~30 MB."""
    service = service_block(COMPOSE.read_text(), name)

    match = re.search(r"^    logging:\n((?:      .*\n|\s*\n)*)", service, re.MULTILINE)
    assert match, f"{name} has no logging:"
    logging = match.group(1)
    assert re.search(r"^      driver: \"?json-file\"?\s*$", logging, re.MULTILINE), logging
    assert re.search(r"^      options:\s*$", logging, re.MULTILINE), logging
    assert re.search(r"^        max-size: \"10m\"\s*$", logging, re.MULTILINE), logging
    assert re.search(r"^        max-file: \"3\"\s*$", logging, re.MULTILINE), logging


@pytest.mark.parametrize(
    ("variable", "target", "source"),
    [
        ("GARMINTOKENS", "/data/garminconnect", "/var/lib/garmin-mcp/garminconnect"),
        ("GARMIN_REPORT_DIR", "/data/reports", "/var/lib/garmin-mcp/reports"),
    ],
)
def test_writable_directories_are_separate_bind_mounts(variable, target, source):
    """The container is read_only, so each directory the server writes to needs its own mount,
    and Docker must not create it as root: the server (10001) could not write there (D11)."""
    service = service_block(COMPOSE.read_text(), "garmin-mcp")

    assert re.search(r"^    read_only: true$", service, re.MULTILINE)
    assert re.search(rf"^      {variable}: {target}$", environment_block(service), re.MULTILINE), (
        service
    )
    mount = (
        f"      - type: bind\n        source: {source}\n        target: {target}\n"
        "        bind:\n          create_host_path: false\n"
    )
    assert mount in service
