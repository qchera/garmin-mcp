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
- `MCPServer.custom_route` adds the unauthenticated `/health`.

Logs go to stderr through the root logger (`log_config=None` stops uvicorn from installing its
own handlers, whose access log writes to stdout). Neither the token nor the Authorization header
is ever logged: uvicorn's access log has only the request line and status.
"""

import hmac
import os
import secrets
import sys

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette import status
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from garmin_mcp.server import build_server

TOKEN_ENV = "GARMIN_MCP_TOKEN"
HOST_ENV = "GARMIN_MCP_HOST"
PORT_ENV = "GARMIN_MCP_PORT"
MIN_TOKEN_LENGTH = 32
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MCP_PATH = "/mcp"
HEALTH_PATH = "/health"


class ConfigError(Exception):
    """HTTP mode cannot start; the message names the env var, never its value."""


def load_token() -> str:
    """GARMIN_MCP_TOKEN, at least MIN_TOKEN_LENGTH characters; ConfigError otherwise."""
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        raise ConfigError(
            f"{TOKEN_ENV} is not set. Generate one with `uv run garmin-mcp-token` "
            f"(at least {MIN_TOKEN_LENGTH} characters) and set it in the environment."
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"{TOKEN_ENV} is too short: it needs at least {MIN_TOKEN_LENGTH} characters. "
            "Generate one with `uv run garmin-mcp-token`."
        )
    return token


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

    A missing, malformed or wrong token gets 401 with a JSON body and `WWW-Authenticate:
    Bearer`, nothing else. The comparison is constant-time (`hmac.compare_digest`). A websocket
    without the token is closed with code 1008 (policy violation) before it reaches the app.
    Lifespan events pass through, so the SDK's session manager still starts; any other scope
    type is dropped.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode()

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
        values = [value for name, value in scope["headers"] if name == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, presented = values[0].partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        return hmac.compare_digest(presented, self._token)


async def health(request: Request) -> Response:
    """Uptime check: no auth, no Garmin call, no data."""
    return JSONResponse({"status": "ok"})


def build_app(token: str) -> ASGIApp:
    """The HTTP server's ASGI app: the 7-tool MCP server at /mcp, /health, bearer auth."""
    server = build_server(remote=True)
    server.custom_route(HEALTH_PATH, methods=["GET"])(health)
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuth(app, token)


def _serve(app: ASGIApp, host: str, port: int) -> None:
    # Same as the SDK's `run_streamable_http_async`, but with logging left to the root logger
    # (stderr) instead of uvicorn's config, whose access log goes to stdout.
    uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_config=None)).run()


def run() -> None:
    """`garmin-mcp --http`: check the config, then serve. Exits 2 with a message on stderr."""
    try:
        token = load_token()
        host, port = bind_address()
    except ConfigError as error:
        print(f"garmin-mcp: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    _serve(build_app(token), host, port)


def token_main() -> None:
    """`garmin-mcp-token`: print a fresh random token for GARMIN_MCP_TOKEN."""
    print(secrets.token_urlsafe(32))
