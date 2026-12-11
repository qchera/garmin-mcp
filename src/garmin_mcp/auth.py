"""Garmin Connect client creation for the server.

`get_client()` returns a `garminconnect.Garmin` client logged in from saved tokens only (the
token directory from GARMINTOKENS, default ~/.garminconnect). It never asks for a password or
an MFA code: the server runs without a terminal. Missing or rejected tokens raise
`GarminAuthRequired`, telling the user to run `garmin-mcp-login` in a terminal.

Tools call Garmin through `call()`, never through the client directly: it turns a token that
Garmin stops accepting into `GarminAuthRequired` and drops the cached client, and a rate limit
into `GarminRateLimited`, and a missing resource (HTTP 404) into `GarminNotFound`.
"""

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import token_file_path

logger = logging.getLogger(__name__)

DEFAULT_TOKEN_DIR = "~/.garminconnect"

_client: Garmin | None = None
# (inode, mtime in ns) of the token file taken right before `_client` logged in from it. The
# library writes the file by replacing it, so a new login by the owner changes both.
_client_stamp: tuple[int, int] | None = None
_client_lock = threading.Lock()


class GarminAuthRequired(Exception):
    """Saved Garmin tokens are missing or no longer accepted; an interactive login is needed."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f"{reason} Run `uv run garmin-mcp-login` in a terminal to log in to Garmin Connect."
        )


class GarminRateLimited(Exception):
    """Garmin answered with a rate limit (HTTP 429/427); retrying later may succeed."""


class GarminNotFound(Exception):
    """Garmin has no such resource (HTTP 404), e.g. an activity id that does not exist or belongs
    to another account. `item` names what was asked for (e.g. "activity id 123"); tools set it,
    `call()` cannot know it. It never holds Garmin's raw error text."""

    def __init__(self, item: str | None = None) -> None:
        self.item = item
        super().__init__(item or "")


def token_dir() -> Path:
    """Directory holding the saved tokens: GARMINTOKENS, default ~/.garminconnect.

    Raises GarminAuthRequired for a `~otheruser` value. The library refuses those paths, but
    only while they are unexpanded, so the check has to run before `expanduser()`.
    Also raises it for inline token JSON (the library accepts that, we need a directory); the
    message never includes the value, since it holds the tokens.
    """
    raw = os.environ.get("GARMINTOKENS") or DEFAULT_TOKEN_DIR
    # Same test as the library's `_looks_like_json` (private, so not imported).
    if raw.strip().startswith(("{", "[")):
        raise GarminAuthRequired("GARMINTOKENS must be a directory path, not inline token data.")
    # Same rule as the library's `^~[^/\\]`: bare `~` and `~/...` are the current user's home.
    if raw.startswith("~") and len(raw) > 1 and raw[1] not in "/\\":
        raise GarminAuthRequired("GARMINTOKENS must not point into another user's home directory.")
    return Path(raw).expanduser()


def saved_token_file(directory: Path) -> Path | None:
    """The library's token file for `directory` if it exists, else None.

    Returns None as well when the library refuses the path (a symlink anywhere in it):
    `Garmin.login()` would not load tokens from it either.
    """
    try:
        path = token_file_path(str(directory))
    except ValueError:
        return None
    return path if path.is_file() else None


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_mtime_ns)


def get_client() -> Garmin:
    """Return a Garmin client logged in from saved tokens, reusing it while the file is unchanged.

    When the token file changed since the cached client logged in (the owner ran
    `garmin-mcp-login` again, or it was removed), the cached client is dropped and a new one
    logs in from the file, so stale tokens are neither used nor written back over the new ones.

    Raises GarminAuthRequired when the token file is missing or Garmin rejects the tokens.
    Rate-limit and connection errors from the library propagate unchanged.
    """
    global _client, _client_stamp
    with _client_lock:
        directory = token_dir()
        token_file = saved_token_file(directory)

        if _client is not None:
            if token_file is not None and _file_stamp(token_file) == _client_stamp:
                return _client
            logger.info("Saved Garmin tokens changed since login; dropping the cached client")
            _client = None
            _client_stamp = None

        if token_file is None:
            logger.info("No saved Garmin tokens in %s", directory)
            raise GarminAuthRequired(f"No saved Garmin tokens in {directory}.")

        # Taken before login: if the owner replaces the file while we log in, the stamp is the
        # old file's and the next call logs in again. A rewrite by the library during login
        # only costs one extra login later.
        stamp = _file_stamp(token_file)
        garmin = Garmin()
        try:
            garmin.login(str(directory))
        except GarminConnectAuthenticationError as error:
            logger.info("Garmin rejected the saved tokens")
            raise GarminAuthRequired("Garmin rejected the saved tokens.") from error

        logger.info("Logged in to Garmin Connect from saved tokens")
        _client = garmin
        _client_stamp = stamp
        return garmin


def _drop_client(garmin: Garmin) -> None:
    global _client, _client_stamp
    with _client_lock:
        if _client is garmin:
            _client = None
            _client_stamp = None


def call(fn: str | Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call Garmin with the cached client: the single way tools reach Garmin.

    `fn` is a `Garmin` method name (`call("get_stats", day)`) or a callable that gets the client
    as its first argument (`call(lambda g, day: g.get_stats(day), day)`).

    Raises GarminAuthRequired (chained to the library's error) when Garmin rejects the tokens,
    and drops the cached client so the next call logs in from the token file again.
    Raises GarminRateLimited (chained) on a rate limit, from the API call or from login, and
    keeps the client. Raises GarminNotFound (chained) on HTTP 404 from the API call (not from
    login) and keeps the client. Other connection errors propagate unchanged and keep the client.
    """
    try:
        garmin = get_client()
    except GarminConnectTooManyRequestsError as error:
        logger.warning("Garmin rate limit during login: %s", error)
        raise GarminRateLimited(str(error)) from error
    # A 404 during login is not "no such item": it propagates as a connection error.
    try:
        if isinstance(fn, str):
            return getattr(garmin, fn)(*args, **kwargs)
        return fn(garmin, *args, **kwargs)
    except GarminConnectAuthenticationError as error:
        logger.info("Garmin rejected the tokens during an API call")
        _drop_client(garmin)
        raise GarminAuthRequired("Garmin no longer accepts the saved tokens.") from error
    except GarminConnectTooManyRequestsError as error:
        logger.warning("Garmin rate limit: %s", error)
        raise GarminRateLimited(str(error)) from error
    except GarminConnectNotFoundError as error:
        raise GarminNotFound() from error
