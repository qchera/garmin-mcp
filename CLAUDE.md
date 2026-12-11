# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Read-only MCP server for Garmin Connect, used from the owner's Claude "Health" project (strength training sets and progression, sleep, HRV, heart rate, stress, body composition). Status and the planned tool list: `README.md`. Decisions and their reasons: `docs/DECISIONS.md` — record new owner decisions there.

## Commands

```bash
uv sync                                   # install deps into .venv (Python 3.12, see .python-version)
uv run pytest                             # all tests (no network)
uv run pytest tests/test_shaping.py::test_name   # a single test
uv run ruff check .                       # lint
uv run ruff format .                      # format
uv run garmin-mcp-login                   # one-time interactive Garmin login (owner runs it, needs password + MFA)
uv run garmin-mcp                         # run the server over stdio
```

## Architecture

- `login_cli.py` is the **only** place that handles the password: one interactive login in a terminal, tokens saved to `GARMINTOKENS` (default `~/.garminconnect/garmin_tokens.json`, mode 600). `auth.get_client()` logs in from those tokens only and must never prompt — the server runs without a terminal; on missing/expired tokens it raises `GarminAuthRequired` telling the user to run `garmin-mcp-login`. It re-logs in from the file when the file changed since login (the owner logged in again). The CLI always logs in with credentials (never reuses saved tokens) and saves with `garmin.client.dump()`.
- **Tools reach Garmin only through `auth.call("method_name", *args)`** (or `auth.call(lambda g, ...: ..., ...)`), never via a client held themselves: `call()` turns a token Garmin rejects mid-session into `GarminAuthRequired` and drops the cached client.
- `tools/` registers MCP tools grouped by domain; every tool only reads from Garmin. Tools call the `garminconnect.Garmin` client and pass raw JSON through `shaping.py`, which trims it to compact fields — keep raw Garmin responses out of tool output.
- Keep tool logic independent of the transport and of where tokens live: deploying as a remote HTTP server is a planned later stage.
- `server.py`: stdout is the MCP stdio channel — log to stderr only, never `print`.

## Library notes (verified against installed versions: garminconnect 0.3.22, mcp 2.3.0)

- garminconnect ≥0.3 has its own login; it does **not** use garth (deprecated). Old garth token files are incompatible.
- MCP SDK v2: `FastMCP` is now `MCPServer` (`from mcp.server import MCPServer`); `mcp.server.fastmcp.*` moved to `mcp.server.mcpserver.*`. Mark tools read-only via tool annotations (`read_only_hint`).
- `download_activity` defaults to TCX; pass `Garmin.ActivityDownloadFormat.ORIGINAL` to get the zip with the `.fit` inside.
- `get_hrv_data` can return `None` (no data for the day).
- Tokens: `Garmin.login(tokenstore=<dir>)` reads/writes `<dir>/garmin_tokens.json` (`~` expanded, symlinks refused). With a tokenstore, `login()` **loads saved tokens first** and uses email/password only if that fails, and it suppresses errors of its own `dump()`. `login(None)` falls back to the `GARMINTOKENS` env var — so `login_cli` removes that variable, calls `login()` and saves with `garmin.client.dump(<dir>)` (writes 0600 via temp file + replace, chmods the dir 0700; raises `ValueError` for a refused path, `OSError` on write). Without email/password, a missing or unreadable token file or a token the API rejects ends in `GarminConnectAuthenticationError`; API calls raise the same on HTTP 401.
- A client loaded from a token file remembers the path and rewrites it on every token refresh (`_persist_tokens`, errors suppressed) — a stale cached client would overwrite tokens from a newer login; hence the file check in `get_client()`.
- `token_file_path()` refuses `~otheruser` paths only before expansion (regex `^~[^/\\]`); `auth.token_dir()` applies the same rule itself because it expands `~`.
- Garmin rate-limits with HTTP 429/427 (`GarminConnectTooManyRequestsError`); avoid fan-out over long date ranges.

## Repository conventions

- The repo is meant to be public: test fixtures under `tests/fixtures/` must be synthetic or anonymized — no real IDs, names, GPS or health values from the owner's account.
- README and `docs/` are in Ukrainian; code, identifiers and comments in English; commits in English (Conventional Commits).
