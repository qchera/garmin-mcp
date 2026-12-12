"""Remote HTTP mode: bearer auth, /health, the 7-tool HTTP server and API impersonation.

Runs the real ASGI app in-process through starlette's TestClient; Garmin is faked (no network).
"""

import asyncio
import logging

import garminconnect
import pytest
import requests
from conftest import FakeGarmin, load, serve, write_token_file
from curl_cffi import requests as cffi_requests
from curl_cffi.const import CurlECode
from curl_cffi.requests import exceptions as cffi_errors
from garminconnect.api import _common as garmin_common
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from garmin_mcp import auth, remote, server

# Synthetic: 43 characters, like `secrets.token_urlsafe(32)`.
TOKEN = "test-token-0123456789-abcdefghijklmnopqrstu"
PROTOCOL = "2025-06-18"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
STDIO_TOOLS = [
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


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


INITIALIZE = rpc(
    "initialize",
    {
        "protocolVersion": PROTOCOL,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
)


@pytest.fixture
def client():
    with TestClient(remote.build_app(TOKEN)) as test_client:
        yield test_client


def bearer(token=TOKEN):
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def post_mcp(client, message, headers=None):
    return client.post("/mcp", json=message, headers=headers if headers is not None else bearer())


# --- bearer auth ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        MCP_HEADERS,
        bearer("wrong-token-0123456789-abcdefghijklmnopqrs"),
        bearer(TOKEN[:-1]),
        bearer(""),
        {**MCP_HEADERS, "Authorization": f"Basic {TOKEN}"},
        {**MCP_HEADERS, "Authorization": TOKEN},
        {**MCP_HEADERS, "Authorization": f"Bearer {TOKEN} extra"},
    ],
    ids=["missing", "wrong", "prefix", "empty", "basic-scheme", "no-scheme", "trailing"],
)
def test_mcp_without_the_right_bearer_token_is_401(client, headers):
    response = post_mcp(client, INITIALIZE, headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"error": "unauthorized"}
    assert TOKEN not in response.text


def test_get_on_mcp_without_a_token_is_401(client):
    response = client.get("/mcp")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_unknown_path_without_a_token_is_401_not_404(client):
    assert client.get("/anything").status_code == 401


def test_bearer_scheme_is_case_insensitive(client):
    headers = {**MCP_HEADERS, "Authorization": f"bearer {TOKEN}"}

    assert post_mcp(client, INITIALIZE, headers).status_code == 200


def test_health_needs_no_token_and_returns_only_status(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# --- MCP over HTTP -------------------------------------------------------------------------


def test_initialize_with_the_token(client):
    response = post_mcp(client, INITIALIZE)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 1
    assert body["result"]["serverInfo"]["name"] == "garmin"


@pytest.mark.parametrize(
    "host",
    # The Funnel name the request arrives with, and the compose service name Tailscale proxies to.
    ["garmin-mcp.tail0000.ts.net", "garmin-mcp:8000"],
)
def test_initialize_accepts_a_non_localhost_host_header(client, host):
    response = post_mcp(client, INITIALIZE, {**bearer(), "Host": host})

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "garmin"


def initialized(client):
    """Initialize, then return the headers for the requests that follow."""
    post_mcp(client, INITIALIZE)
    return {**bearer(), "MCP-Protocol-Version": PROTOCOL}


GET_HRV = rpc("tools/call", {"name": "get_hrv", "arguments": {"start_date": "2026-01-11"}}, 3)


def tool_names(client):
    headers = initialized(client)
    response = post_mcp(client, rpc("tools/list", request_id=2), headers)
    assert response.status_code == 200
    return sorted(tool["name"] for tool in response.json()["result"]["tools"])


def test_tools_list_over_http_has_ten_tools_without_the_download(client):
    names = tool_names(client)

    assert len(names) == 10
    assert "download_activity_fit" not in names
    assert names == [name for name in STDIO_TOOLS if name != "download_activity_fit"]


def test_tools_call_get_hrv_returns_data_from_garmin(client, monkeypatch):
    calls = serve(monkeypatch, load("hrv_data_range.json"))
    headers = initialized(client)

    response = post_mcp(client, GET_HRV, headers)

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    nights = result["structuredContent"]["nights"]
    assert nights[0]["date"] == "2026-01-11"
    assert nights[0]["last_night_avg"] == 52
    assert calls == [("get_hrv_data_range", ("2026-01-11", "2026-01-11"), {})]


def test_stdio_server_keeps_all_eleven_tools():
    names = sorted(tool.name for tool in asyncio.run(server.mcp.list_tools()))

    assert len(names) == 11
    assert names == STDIO_TOOLS


def test_http_server_tools_keep_their_annotations():
    tools = asyncio.run(server.build_server(remote=True).list_tools())

    assert all(tool.annotations.read_only_hint is True for tool in tools)


# --- startup checks ------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "x" * 31], ids=["unset", "empty", "short"])
def test_startup_refuses_a_missing_or_short_token(monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv(remote.TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(remote.TOKEN_ENV, value)

    with pytest.raises(SystemExit) as exit_info:
        remote.run()

    assert exit_info.value.code != 0
    err = capsys.readouterr().err
    assert remote.TOKEN_ENV in err
    assert "32" in err
    if value:
        assert value not in err


def test_load_token_accepts_32_characters(monkeypatch):
    monkeypatch.setenv(remote.TOKEN_ENV, "y" * 32)

    assert remote.load_token() == "y" * 32


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, ("127.0.0.1", 8000)),
        ({"GARMIN_MCP_HOST": "0.0.0.0", "GARMIN_MCP_PORT": "9123"}, ("0.0.0.0", 9123)),
    ],
)
def test_bind_address_from_env(monkeypatch, env, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert remote.bind_address() == expected


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_bad_port_refuses_to_start(monkeypatch, capsys, port):
    monkeypatch.setenv(remote.TOKEN_ENV, TOKEN)
    monkeypatch.setenv("GARMIN_MCP_PORT", port)

    with pytest.raises(SystemExit):
        remote.run()

    assert "GARMIN_MCP_PORT" in capsys.readouterr().err


def test_run_serves_on_the_configured_address(monkeypatch):
    monkeypatch.setenv(remote.TOKEN_ENV, TOKEN)
    monkeypatch.setenv("GARMIN_MCP_PORT", "8765")
    served = {}

    def fake_serve(app, host, port):
        served.update(app=app, host=host, port=port)

    monkeypatch.setattr(remote, "_serve", fake_serve)

    remote.run()

    assert served["host"] == "127.0.0.1"
    assert served["port"] == 8765
    assert callable(served["app"])


def test_main_dispatches_on_the_http_flag(monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "run", lambda: seen.append("http"))
    monkeypatch.setattr(server.mcp, "run", lambda transport: seen.append(transport))

    server.main(["--http"])
    server.main([])

    assert seen == ["http", "stdio"]


def test_token_command_prints_a_fresh_long_token(capsys):
    remote.token_main()
    first = capsys.readouterr().out.strip()
    remote.token_main()
    second = capsys.readouterr().out.strip()

    assert len(first) >= 32
    assert first != second


# --- the token never reaches the logs ------------------------------------------------------


def test_token_is_never_logged(client, monkeypatch, caplog):
    serve(monkeypatch, load("hrv_data_range.json"))
    caplog.set_level(logging.DEBUG)

    post_mcp(client, INITIALIZE, bearer("wrong-token-0123456789-abcdefghijklmnopqrs"))
    post_mcp(client, INITIALIZE, MCP_HEADERS)
    assert post_mcp(client, INITIALIZE).status_code == 200
    headers = {**bearer(), "MCP-Protocol-Version": PROTOCOL}
    assert post_mcp(client, GET_HRV, headers).status_code == 200

    assert caplog.records  # something was logged, so the check below means something
    for record in caplog.records:
        text = record.getMessage()
        assert TOKEN not in text
        assert "wrong-token" not in text
        assert "authorization" not in text.lower()


# --- API impersonation hook ----------------------------------------------------------------


class FakeApiClient:
    """Stands in for `garminconnect.client.Client` with the attribute the hook replaces."""

    def __init__(self):
        self._api_session = original_session


original_session = object()


class FakeCffiSession:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.fixture
def cffi(monkeypatch):
    monkeypatch.setattr(auth, "_cffi_session", lambda: FakeCffiSession(**auth.IMPERSONATE_OPTIONS))


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "True"])
def test_impersonation_on_replaces_the_api_session(monkeypatch, cffi, value):
    monkeypatch.setenv(auth.IMPERSONATE_ENV, value)
    garmin = FakeGarmin()
    garmin.client = FakeApiClient()

    auth.apply_api_impersonation(garmin)

    session = garmin.client._api_session
    assert isinstance(session, FakeCffiSession)
    assert session.kwargs["impersonate"] == "chrome"
    assert session.kwargs["discard_cookies"] is True


@pytest.mark.parametrize("value", [None, "", "0", "false", "no"])
def test_impersonation_off_leaves_the_session(monkeypatch, cffi, value):
    if value is None:
        monkeypatch.delenv(auth.IMPERSONATE_ENV, raising=False)
    else:
        monkeypatch.setenv(auth.IMPERSONATE_ENV, value)
    garmin = FakeGarmin()
    garmin.client = FakeApiClient()

    auth.apply_api_impersonation(garmin)

    assert garmin.client._api_session is original_session


def test_impersonation_fails_loudly_without_the_private_attribute(monkeypatch, cffi, caplog):
    monkeypatch.setenv(auth.IMPERSONATE_ENV, "1")
    garmin = FakeGarmin()  # its client has no `_api_session`

    with pytest.raises(RuntimeError, match="_api_session"):
        auth.apply_api_impersonation(garmin)

    assert any("_api_session" in r.getMessage() for r in caplog.records)


def test_get_client_applies_impersonation_before_login(monkeypatch, cffi, token_dir):
    monkeypatch.setenv(auth.IMPERSONATE_ENV, "1")
    write_token_file(str(token_dir), '{"di_token": "x"}')
    sessions_at_login = []

    def login(self, *args, **kwargs):
        sessions_at_login.append(self.client._api_session)

    monkeypatch.setattr(FakeGarmin, "login", login)
    monkeypatch.setattr(
        FakeGarmin,
        "__init__",
        lambda self, *a, **k: setattr(self, "client", FakeApiClient()),
    )

    garmin = auth.get_client()

    assert isinstance(garmin.client._api_session, FakeCffiSession)
    assert isinstance(sessions_at_login[0], FakeCffiSession)


# --- retries through the impersonated session ----------------------------------------------
# garminconnect 0.3.22 retries only `requests.ConnectionError`/`requests.Timeout`
# (api/_common.py `_handle_api_errors`); curl_cffi 0.17.1 raises its own classes, which are not
# subclasses of those. The impersonated session must re-raise them as `requests`' classes.


class FakeResponse:
    """The parts of a curl_cffi response that garminconnect's `_run_request` reads."""

    def __init__(self, status_code=200):
        self.status_code = status_code

    def json(self):
        return {"ok": True} if self.status_code == 200 else {"message": "synthetic"}


def impersonated_garmin(monkeypatch, outcomes):
    """A real `Garmin` with impersonation on; curl_cffi's `request` yields `outcomes` in order.

    An outcome is an exception factory (raised) or a status code (a FakeResponse). Returns the
    client, the list of requests made and the list of backoff sleeps.
    """
    monkeypatch.setenv(auth.IMPERSONATE_ENV, "1")
    garmin = garminconnect.Garmin()
    garmin.client.di_token = "synthetic-token"
    monkeypatch.setattr(garmin.client, "_token_expires_soon", lambda: False)
    auth.apply_api_impersonation(garmin)

    attempts = []
    pending = list(outcomes)

    def fake_request(self, method, url, **kwargs):
        attempts.append((method, url))
        outcome = pending.pop(0)
        if callable(outcome):
            raise outcome()
        return FakeResponse(outcome)

    monkeypatch.setattr(cffi_requests.Session, "request", fake_request)
    sleeps = []
    monkeypatch.setattr(garmin_common.time, "sleep", sleeps.append)
    return garmin, attempts, sleeps


HRV_PATH = "/hrv-service/hrv/2026-12-01"


# Every curl_cffi error class Session.request raises for a transport failure (curl_cffi 0.17.1
# `CODE2ERROR`): HTTP/2, HTTP/2 stream and partial-file failures are `HTTPError`/`IncompleteRead`,
# not `ConnectionError`, and must be retried too.
@pytest.mark.parametrize(
    "make_error",
    [
        lambda: cffi_errors.Timeout("Operation timed out", CurlECode.OPERATION_TIMEDOUT),
        lambda: cffi_errors.ConnectionError("Failed to connect", CurlECode.COULDNT_CONNECT),
        lambda: cffi_errors.DNSError("Could not resolve", CurlECode.COULDNT_RESOLVE_HOST),
        lambda: cffi_errors.HTTPError("HTTP/2 framing layer", CurlECode.HTTP2),
        lambda: cffi_errors.HTTPError("HTTP/2 stream 1 was not closed", CurlECode.HTTP2_STREAM),
        lambda: cffi_errors.IncompleteRead("transfer closed early", CurlECode.PARTIAL_FILE),
    ],
    ids=["timeout", "connection", "dns", "http2", "http2-stream", "incomplete-read"],
)
def test_impersonated_session_keeps_the_library_retry(monkeypatch, make_error):
    garmin, attempts, sleeps = impersonated_garmin(monkeypatch, [make_error, 200])

    result = garmin.connectapi(HRV_PATH)

    assert result == {"ok": True}
    assert len(attempts) == 2
    assert len(sleeps) == 1


def test_a_404_response_is_not_found_without_retry(monkeypatch):
    garmin, attempts, sleeps = impersonated_garmin(monkeypatch, [404])
    monkeypatch.setattr(auth, "get_client", lambda: garmin)

    with pytest.raises(auth.GarminNotFound) as caught:
        auth.call("connectapi", HRV_PATH, cache=False)

    assert isinstance(caught.value.__cause__, garminconnect.GarminConnectNotFoundError)
    assert len(attempts) == 1
    assert sleeps == []


def test_a_5xx_response_keeps_the_library_retry_and_error(monkeypatch):
    garmin, attempts, sleeps = impersonated_garmin(monkeypatch, [500, 500, 500, 500])
    monkeypatch.setattr(auth, "get_client", lambda: garmin)

    with pytest.raises(auth.GarminUnavailable) as caught:
        auth.call("connectapi", HRV_PATH, cache=False)

    # garminconnect's default retry_attempts=3: 4 requests, 3 backoff sleeps, its own message.
    assert len(attempts) == 4
    assert len(sleeps) == 3
    assert "API Error 500" in str(caught.value)
    assert isinstance(caught.value.__cause__, garminconnect.GarminConnectConnectionError)


def test_impersonated_session_translates_errors_with_the_cause_chained(monkeypatch):
    original = cffi_errors.Timeout("Operation timed out", CurlECode.OPERATION_TIMEDOUT)

    def fake_request(self, method, url, **kwargs):
        raise original

    monkeypatch.setattr(cffi_requests.Session, "request", fake_request)
    session = auth._cffi_session()

    with pytest.raises(requests.exceptions.Timeout) as caught:
        session.request("GET", "https://example.invalid/")

    assert caught.value.__cause__ is original
    assert session.impersonate == "chrome"
    # Status errors stay out of `request()`: the session never raises for a 4xx/5xx itself.
    assert session.raise_for_status is False


def test_impersonated_session_turns_other_curl_errors_into_connection_errors(monkeypatch):
    original = cffi_errors.HTTPError("HTTP/2 stream 1 was not closed", CurlECode.HTTP2_STREAM)

    def fake_request(self, method, url, **kwargs):
        raise original

    monkeypatch.setattr(cffi_requests.Session, "request", fake_request)

    with pytest.raises(requests.exceptions.ConnectionError) as caught:
        auth._cffi_session().request("GET", "https://example.invalid/")

    assert caught.value.__cause__ is original


def test_impersonated_session_leaves_non_curl_errors_alone(monkeypatch):
    original = TypeError("unexpected keyword argument")

    def fake_request(self, method, url, **kwargs):
        raise original

    monkeypatch.setattr(cffi_requests.Session, "request", fake_request)

    with pytest.raises(TypeError) as caught:
        auth._cffi_session().request("GET", "https://example.invalid/")

    assert caught.value is original


def test_impersonated_session_leaves_other_errors_alone(monkeypatch):
    original = cffi_errors.InvalidURL("bad url", CurlECode.URL_MALFORMAT)

    def fake_request(self, method, url, **kwargs):
        raise original

    monkeypatch.setattr(cffi_requests.Session, "request", fake_request)

    with pytest.raises(cffi_errors.InvalidURL):
        auth._cffi_session().request("GET", "https://example.invalid/")


# --- non-HTTP ASGI scopes ------------------------------------------------------------------


class RecordingApp:
    """Inner ASGI app: records scope types; accepts websockets; runs the lifespan protocol."""

    def __init__(self):
        self.scopes = []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope["type"])
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        elif scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": "hello"})
            await send({"type": "websocket.close", "code": 1000})
        else:
            await JSONResponse({"inner": True})(scope, receive, send)


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token-0123456789-abcdefghijklmnopqrs"}],
    ids=["missing", "wrong"],
)
def test_websocket_without_the_token_is_closed_with_1008(headers):
    inner = RecordingApp()
    with (
        TestClient(remote.BearerAuth(inner, TOKEN)) as test_client,
        pytest.raises(WebSocketDisconnect) as caught,
        test_client.websocket_connect("/mcp", headers=headers),
    ):
        pass

    assert caught.value.code == 1008
    assert "websocket" not in inner.scopes


def test_websocket_with_the_token_reaches_the_app():
    inner = RecordingApp()
    with (
        TestClient(remote.BearerAuth(inner, TOKEN)) as test_client,
        test_client.websocket_connect("/mcp", headers={"Authorization": f"Bearer {TOKEN}"}) as ws,
    ):
        assert ws.receive_text() == "hello"

    assert "websocket" in inner.scopes


def test_lifespan_passes_through_and_http_is_unchanged():
    inner = RecordingApp()
    with TestClient(remote.BearerAuth(inner, TOKEN)) as test_client:
        assert inner.scopes == ["lifespan"]
        assert test_client.get("/mcp").status_code == 401
        allowed = test_client.get("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})

    assert allowed.status_code == 200
    assert allowed.json() == {"inner": True}
    assert inner.scopes == ["lifespan", "http"]


def test_unknown_scope_type_does_not_reach_the_app():
    inner = RecordingApp()

    async def never(*args):
        raise AssertionError("must not be called")

    asyncio.run(remote.BearerAuth(inner, TOKEN)({"type": "custom"}, never, never))

    assert inner.scopes == []
