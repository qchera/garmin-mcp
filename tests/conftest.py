"""Shared test setup: keep every test away from the real home directory, env and Garmin."""

import asyncio
import json
import os
from pathlib import Path
from typing import ClassVar

import pytest
from garminconnect.client import token_file_path

from garmin_mcp import auth, cache, login_cli, server

EMAIL = "someone@example.com"
PASSWORD = "fake-password-for-tests"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point HOME at a temp dir and drop Garmin env vars so no test reads real tokens."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "GARMINTOKENS",
        "GARMIN_EMAIL",
        "GARMIN_PASSWORD",
        "GARMIN_MCP_TOKEN",
        "GARMIN_MCP_HOST",
        "GARMIN_MCP_PORT",
        "GARMIN_API_IMPERSONATE",
        "GARMIN_WIDGET_TOKEN",
        "GARMIN_WIDGET_CYCLE",
        "GARMIN_REPORT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str):
    """A synthetic Garmin response from tests/fixtures."""
    return json.loads((FIXTURES / name).read_text())


def personal_values(raw):
    """Values of personal fields (`owner*`, `userProfileId/PK/Pk`) anywhere in a raw response."""
    found = []

    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower().startswith(("owner", "userprofile")):
                    found.append(str(item))
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(raw)
    return found


def assert_no_personal_data(result, *raw_responses):
    """No personal field name or value of `raw_responses` in a tool result (CallToolResult)."""
    values = [value for raw in raw_responses for value in personal_values(raw)]
    assert values  # the raw responses really carry personal fields
    for text in (json.dumps(result.structured_content), *(c.text for c in result.content)):
        assert "owner" not in text.lower()
        assert "userprofile" not in text.lower()
        for value in values:
            assert value not in text


def call_tool(name, arguments):
    """Call a tool through the MCP server, as a client would."""
    return asyncio.run(server.mcp.call_tool(name, arguments))


def serve(monkeypatch, respond):
    """Replace `auth.call`; returns the list of recorded `(fn, args, kwargs)` calls.

    `respond` is a fixed response or a callable `(fn, *args) -> response`. A response that is
    an exception is raised instead of returned.
    """
    calls: list[tuple] = []

    def fake_call(fn, /, *args, **kwargs):
        calls.append((fn, args, kwargs))
        response = respond(fn, *args) if callable(respond) else respond
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(auth, "call", fake_call)
    return calls


STALE_TOKENS = '{"di_token": "stale"}'
FRESH_TOKENS = '{"di_token": "fresh"}'


def write_token_file(path: str, content: str) -> None:
    """Write the library's token file for `path` with mode 600."""
    token_file = token_file_path(path)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(content)


class FakeTokenClient:
    """Stands in for `Garmin.client` (garminconnect.client.Client); only `dump` is used.

    `dump` writes FRESH_TOKENS to the token file, as the library does; `dump_error` makes it
    raise instead.
    """

    dump_error: Exception | None = None

    def __init__(self):
        self.dump_calls: list[str] = []

    def dump(self, path):
        self.dump_calls.append(path)
        if FakeTokenClient.dump_error is not None:
            raise FakeTokenClient.dump_error
        write_token_file(path, FRESH_TOKENS)


class FakeGarmin:
    """Stands in for garminconnect.Garmin; records every construction and login.

    Like the library, `login()` without a tokenstore falls back to GARMINTOKENS; each login
    records the tokenstore it would use. With `saves_tokens`, a login with a tokenstore that has
    no token file yet writes it with mode 600 (the library's own best-effort dump).
    `login_error` makes login raise instead. `api_error` makes `get_stats` (a stand-in for any
    API method) raise.
    """

    instances: ClassVar[list["FakeGarmin"]] = []
    login_error: Exception | None = None
    api_error: Exception | None = None
    saves_tokens = True

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.login_calls: list[tuple] = []
        self.login_tokenstores: list[str | None] = []
        self.client = FakeTokenClient()
        FakeGarmin.instances.append(self)

    def login(self, *args, **kwargs):
        self.login_calls.append((args, kwargs))
        tokenstore = (args[0] if args else kwargs.get("tokenstore")) or os.getenv("GARMINTOKENS")
        self.login_tokenstores.append(tokenstore)
        if FakeGarmin.login_error is not None:
            raise FakeGarmin.login_error
        # Like the library: an existing token file is only loaded, not rewritten.
        if FakeGarmin.saves_tokens and args and not token_file_path(args[0]).exists():
            write_token_file(args[0], '{"di_token": "x"}')

    def get_stats(self, *args, **kwargs):
        if FakeGarmin.api_error is not None:
            raise FakeGarmin.api_error
        return {"instance": self, "args": args, "kwargs": kwargs}

    @classmethod
    def total_login_calls(cls) -> int:
        return sum(len(g.login_calls) for g in cls.instances)


@pytest.fixture(autouse=True)
def fake_garmin(monkeypatch):
    """Replace Garmin in both modules and start every test with an empty client cache."""
    FakeGarmin.instances = []
    FakeGarmin.login_error = None
    FakeGarmin.api_error = None
    FakeGarmin.saves_tokens = True
    FakeTokenClient.dump_error = None
    monkeypatch.setattr(auth, "Garmin", FakeGarmin)
    monkeypatch.setattr(login_cli, "Garmin", FakeGarmin)
    monkeypatch.setattr(auth, "_client", None)
    return FakeGarmin


@pytest.fixture(autouse=True)
def empty_response_cache():
    """Start every test with an empty `auth.call` response cache."""
    cache.clear()


class Recorder:
    """Records the Garmin API calls FakeGarmin receives (see the `garmin` fixture).

    `responses[method]` overrides the answer: a value, an exception to raise, or a callable
    `(*args) -> value or exception`. Without one, a method answers `{"method", "args"}`.
    """

    METHODS = (
        "download_activity",
        "get_activities_by_date",
        "get_activity",
        "get_activity_exercise_sets",
        "get_activity_types",
        "get_body_composition",
        "get_hrv_data_range",
        "get_sleep_data",
        "get_training_readiness_range",
        "get_training_status",
        "get_user_summary",
    )

    def __init__(self):
        self.calls: list[tuple] = []
        self.responses: dict[str, object] = {}

    def count(self, method):
        return sum(1 for c in self.calls if c[0] == method)

    def first_args(self, method):
        """The first argument of every call of `method`, in order (e.g. the days asked)."""
        return [c[1][0] for c in self.calls if c[0] == method]

    def method(self, name):
        recorder = self

        def fake(self, *args, **kwargs):
            recorder.calls.append((name, args, kwargs))
            response = recorder.responses.get(name, {"method": name, "args": list(args)})
            if callable(response):
                response = response(*args)
            if isinstance(response, BaseException):
                raise response
            return response

        return fake


@pytest.fixture
def garmin(monkeypatch):
    """FakeGarmin API methods that record their calls, for tests through the real `auth.call`."""
    recorder = Recorder()
    for name in Recorder.METHODS:
        monkeypatch.setattr(FakeGarmin, name, recorder.method(name), raising=False)
    return recorder


@pytest.fixture
def token_dir(tmp_path, monkeypatch):
    """GARMINTOKENS pointed at a temp directory that does not exist yet."""
    directory = tmp_path / "tokens"
    monkeypatch.setenv("GARMINTOKENS", str(directory))
    return directory


@pytest.fixture
def credentials_env(monkeypatch):
    """GARMIN_EMAIL and GARMIN_PASSWORD set, so login_cli does not prompt for them."""
    monkeypatch.setenv("GARMIN_EMAIL", EMAIL)
    monkeypatch.setenv("GARMIN_PASSWORD", PASSWORD)
