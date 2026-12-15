"""Remote mode (D8): the "garmin" MCP server over Streamable HTTP, behind a static bearer token.

`garmin-mcp --http` serves MCP at `/mcp` on GARMIN_MCP_HOST:GARMIN_MCP_PORT (default
127.0.0.1:8000). Every request needs `Authorization: Bearer <GARMIN_MCP_TOKEN>`, except
`GET /health`. The server never logs in to Garmin itself: it uses the token files copied from
the owner's Mac, like the stdio mode (`auth.get_client`).

SDK pieces (mcp 2.3.0, `mcp/server/mcpserver/server.py`, `docs/run/deploy.md`):
- `MCPServer.streamable_http_app(...)` builds the Starlette app; its lifespan runs the session
  manager, so the app is served as is, wrapped by `BearerAuth` (not mounted, which would skip
  that lifespan).
- `stateless_http=True`: no in-memory `Mcp-Session-Id` sessions for 2025-era clients. A restart
  or a proxy reconnect then never ends in "404 Session not found", and no tool needs the
  server-to-client back channel (sampling, elicitation, progress). 2026-07-28 clients are
  sessionless anyway.
- `json_response=True`: each POST gets one JSON body instead of an SSE stream; nothing here
  streams, and plain JSON passes any proxy unbuffered.
- DNS-rebinding protection off (`TransportSecuritySettings(enable_dns_rebinding_protection=
  False)`): behind Tailscale Funnel or a reverse proxy the Host header is the public name, which
  the SDK's localhost default rejects with 421. The bearer token is what stops a rebound web
  page: it cannot know the token.
- `MCPServer.custom_route` adds the unauthenticated `/health` and, with GARMIN_WIDGET_TOKEN set,
  `GET /widget` (D11, `widget.py`), which has its own token: that token opens nothing else and
  the main one does not open it. The same setting starts the background report refresh, inside
  the app's lifespan next to the session manager.

Logs go to stderr through the root logger (`log_config=None` stops uvicorn from installing its
own handlers, whose access log writes to stdout). Neither the token nor the Authorization header
is ever logged: uvicorn's access log has only the request line and status.
"""

import hmac
import logging
import os
import secrets
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette import status
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from garmin_mcp import widget as widget_data
from garmin_mcp.reports import ReportStore
from garmin_mcp.server import build_server

logger = logging.getLogger(__name__)

TOKEN_ENV = "GARMIN_MCP_TOKEN"
HOST_ENV = "GARMIN_MCP_HOST"
PORT_ENV = "GARMIN_MCP_PORT"
MIN_TOKEN_LENGTH = 32
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MCP_PATH = "/mcp"
HEALTH_PATH = "/health"
WIDGET_PATH = "/widget"
WIDGET_TOKEN_ENV = "GARMIN_WIDGET_TOKEN"
WIDGET_CYCLE_ENV = "GARMIN_WIDGET_CYCLE"
REPORT_DIR_ENV = "GARMIN_REPORT_DIR"


class ConfigError(Exception):
    """HTTP mode cannot start; the message names the env var, never its value."""


def _check_length(name: str, token: str) -> None:
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"{name} is too short: it needs at least {MIN_TOKEN_LENGTH} characters. "
            "Generate one with `uv run garmin-mcp-token`."
        )


def load_token() -> str:
    """GARMIN_MCP_TOKEN, at least MIN_TOKEN_LENGTH characters; ConfigError otherwise."""
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        raise ConfigError(
            f"{TOKEN_ENV} is not set. Generate one with `uv run garmin-mcp-token` "
            f"(at least {MIN_TOKEN_LENGTH} characters) and set it in the environment."
        )
    _check_length(TOKEN_ENV, token)
    return token


@dataclass(frozen=True)
class WidgetConfig:
    """`GET /widget`: its own bearer token, the workout cycle and where reports are stored
    (None: in memory only)."""

    token: str = field(repr=False)
    cycle: tuple[str, ...]
    report_dir: Path | None = None


def load_widget(main_token: str) -> WidgetConfig | None:
    """The widget's settings, or None (the route is off) without GARMIN_WIDGET_TOKEN.

    ConfigError for a token that is short or equal to the main one, and for a cycle that is
    empty or repeats a name (the workout after it would be ambiguous). Warns when
    GARMIN_REPORT_DIR is not set.
    """
    token = os.environ.get(WIDGET_TOKEN_ENV, "")
    if not token:
        return None
    _check_length(WIDGET_TOKEN_ENV, token)
    if hmac.compare_digest(token.encode(), main_token.encode()):
        raise ConfigError(f"{WIDGET_TOKEN_ENV} must not be the same token as {TOKEN_ENV}.")

    names = (name.strip() for name in os.environ.get(WIDGET_CYCLE_ENV, "").split(","))
    cycle = tuple(name for name in names if name)
    if not cycle:
        raise ConfigError(
            f"{WIDGET_CYCLE_ENV} is empty: {WIDGET_TOKEN_ENV} needs it, as comma-separated "
            "workout names in order."
        )
    if len({widget_data.workout_key(name) for name in cycle}) < len(cycle):
        raise ConfigError(f"{WIDGET_CYCLE_ENV} must not repeat a workout name.")

    directory = os.environ.get(REPORT_DIR_ENV, "")
    if not directory:
        logger.warning("%s is not set: the widget's reports are lost on restart", REPORT_DIR_ENV)
    return WidgetConfig(token, cycle, Path(directory).expanduser() if directory else None)


def bind_address() -> tuple[str, int]:
    """(host, port) from GARMIN_MCP_HOST / GARMIN_MCP_PORT; ConfigError for a bad port."""
    host = os.environ.get(HOST_ENV) or DEFAULT_HOST
    raw_port = os.environ.get(PORT_ENV) or str(DEFAULT_PORT)
    try:
        port = int(raw_port)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise ConfigError(f"{PORT_ENV} must be a port number from 1 to 65535.")
    return host, port


class BearerAuth:
    """ASGI middleware: every HTTP request but `GET /health` needs the bearer token.

    With `widget_token`, HTTP requests whose path is exactly `/widget` need that token instead,
    and it is accepted nowhere else. The path compared is `scope["path"]`, the decoded one
    Starlette routes by, so no spelling of another route's path passes for it.

    A missing, malformed or wrong token gets 401 with a JSON body and `WWW-Authenticate:
    Bearer`, nothing else. The comparison is constant-time (`hmac.compare_digest`). A websocket
    without the token is closed with code 1008 (policy violation) before it reaches the app.
    Lifespan events pass through, so the SDK's session manager still starts; any other scope
    type is dropped.
    """

    def __init__(self, app: ASGIApp, token: str, widget_token: str | None = None) -> None:
        self.app = app
        self._token = token.encode()
        self._widget_token = None if widget_token is None else widget_token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan" or (kind in ("http", "websocket") and self._allowed(scope)):
            await self.app(scope, receive, send)
        elif kind == "http":
            response = JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
        elif kind == "websocket":
            await WebSocketClose(code=status.WS_1008_POLICY_VIOLATION)(scope, receive, send)

    def _allowed(self, scope: Scope) -> bool:
        if (
            scope["type"] == "http"
            and scope["path"] == HEALTH_PATH
            and scope["method"] in ("GET", "HEAD")
        ):
            return True
        expected = self._token
        if self._widget_token is not None and scope["path"] == WIDGET_PATH:
            if scope["type"] != "http":
                return False
            expected = self._widget_token
        values = [value for name, value in scope["headers"] if name == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, presented = values[0].partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        return hmac.compare_digest(presented, expected)


async def health(request: Request) -> Response:
    """Uptime check: no auth, no Garmin call, no data."""
    return JSONResponse({"status": "ok"})


def _refresh_in_background(app: Starlette, data: widget_data.Widget) -> None:
    """Run `keep_fresh` for as long as the app's own lifespan (the MCP session manager) runs."""
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[Any]:
        async with inner(app) as state, anyio.create_task_group() as tasks:
            tasks.start_soon(widget_data.keep_fresh, data)
            yield state
            tasks.cancel_scope.cancel()

    app.router.lifespan_context = lifespan


def build_app(token: str, widget: WidgetConfig | None = None) -> ASGIApp:
    """The HTTP server's ASGI app: the MCP server at /mcp, /health, bearer auth and, with
    `widget`, GET /widget, reports stored from `get_daily_brief` calls and their refresh."""
    data = None
    if widget is not None:
        data = widget_data.Widget(widget.cycle, ReportStore(widget.report_dir))
    server = build_server(remote=True, on_daily_brief=data and data.record_brief)
    server.custom_route(HEALTH_PATH, methods=["GET"])(health)

    if data is not None:

        async def widget_route(request: Request) -> Response:
            try:
                body, code = await anyio.to_thread.run_sync(data.answer), 200
            except widget_data.Unavailable as error:
                body, code = {"error": error.code}, 503
            return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})

        server.custom_route(WIDGET_PATH, methods=["GET"])(widget_route)

    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if data is not None:
        _refresh_in_background(app, data)
    return BearerAuth(app, token, None if widget is None else widget.token)


def _serve(app: ASGIApp, host: str, port: int) -> None:
    # Same as the SDK's `run_streamable_http_async`, but with logging left to the root logger
    # (stderr) instead of uvicorn's config, whose access log goes to stdout.
    uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_config=None)).run()


def run() -> None:
    """`garmin-mcp --http`: check the config, then serve. Exits 2 with a message on stderr."""
    try:
        token = load_token()
        widget = load_widget(token)
        host, port = bind_address()
    except ConfigError as error:
        print(f"garmin-mcp: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    _serve(build_app(token, widget), host, port)


def token_main() -> None:
    """`garmin-mcp-token`: print a fresh random token for GARMIN_MCP_TOKEN."""
    print(secrets.token_urlsafe(32))
