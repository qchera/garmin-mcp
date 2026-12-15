"""Garmin Connect client creation for the server.

`get_client()` returns a `garminconnect.Garmin` client logged in from saved tokens only (the
token directory from GARMINTOKENS, default ~/.garminconnect). It never asks for a password or
an MFA code: the server runs without a terminal. Missing or rejected tokens raise
`GarminAuthRequired`, telling the user to run `garmin-mcp-login` in a terminal.

Tools call Garmin through `call()`, never through the client directly: it turns a token that
Garmin stops accepting into `GarminAuthRequired` and drops the cached client, a rate limit into
`GarminRateLimited`, a connection error during login into `GarminLoginFailed`, a profile the
library cannot load into `GarminProfileUnavailable` (or `GarminNoDisplayName`), a missing
resource (HTTP 404) into `GarminNotFound`, an empty or privacy-protected answer into
`GarminNoData` and any other connection error into `GarminUnavailable`. Tools catch only these,
never garminconnect's own error classes.

`call()` also decides what goes into the in-memory response cache (`cache.py`, D7): answers of
methods called by name, under the caller's `cache=` policy (see `call`). Callables are never
cached. The cache is dropped with the client (Garmin rejected the tokens, or the token file
changed).
"""

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import requests
from curl_cffi import CurlError
from curl_cffi import requests as cffi_requests
from curl_cffi.requests import exceptions as cffi_errors
from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import token_file_path

from garmin_mcp import cache as response_cache
from garmin_mcp.cache import STABLE

logger = logging.getLogger(__name__)

DEFAULT_TOKEN_DIR = "~/.garminconnect"

_client: Garmin | None = None
# (inode, mtime in ns) of the token file taken right before `_client` logged in from it. The
# library writes the file by replacing it, so a new login by the owner changes both.
_client_stamp: tuple[int, int] | None = None
_client_lock = threading.Lock()

# The `cache=` policy of `call()`: True (by the dates in the arguments), False, or STABLE.
CachePolicy = bool | Literal["stable"]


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


class GarminNoData(GarminNotFound):
    """Garmin answered with nothing at all (the library's "No data received from server", raised
    by `get_user_summary` for a day without data): treated like a missing item."""


class GarminLoginFailed(Exception):
    """A connection error while logging in from the saved tokens (network, 5xx, even a 404).

    Not a GarminUnavailable: per-day loops and fallbacks catch that one and would log in again
    for every day. This one aborts the whole tool call once."""


class GarminProfileUnavailable(Exception):
    """The library could not load the profile (display name) a request needs, for any reason:
    a rejected token, a rate limit, a 5xx or a network error (it wraps them all in one message).

    Not classified by its cause and not a GarminUnavailable: per-day loops and fallbacks let it
    through, so the whole tool call aborts once. The client is kept; if the tokens really are
    invalid, the next API call gets a 401 and becomes GarminAuthRequired."""


class GarminNoDisplayName(GarminProfileUnavailable):
    """The profile loaded but has no display name, so requests that need it cannot be made."""


class GarminUnavailable(Exception):
    """Any other Garmin connection error (e.g. a 5xx after the library's retries, a network
    failure). Deliberately not mapped to a ToolError: the model sees only the SDK's generic
    "Error executing tool" text, never Garmin's raw error."""


# The library's message for an empty answer (`get_user_summary`, garminconnect 0.3.22).
_NO_DATA_MESSAGE = "No data received from server"
# The library's GarminConnectAuthenticationError for an answer with `privacyProtected: true`
# (garminconnect 0.3.22, api/health.py:143-144, `get_user_summary`): not a rejected token.
# A real 401 reads "Authentication failed: ..." (api/_common.py:670-672).
_PRIVACY_PROTECTED_MESSAGE = "Authentication error"
# The library's GarminConnectConnectionError when the profile (display name) cannot be loaded
# (garminconnect 0.3.22, api/base.py:864-868, `_require_display_name`, used by
# `get_user_summary` and `get_sleep_data`). It wraps whatever `_load_social_profile` raised.
_PROFILE_FAILED_MESSAGE = (
    "Could not load the Garmin social profile, so the display name required for this request "
    "is unavailable. Please log in again."
)
# The library's GarminConnectConnectionError when the profile loaded without a display name
# (garminconnect 0.3.22, api/base.py:870-873, `_require_display_name`).
_NO_DISPLAY_NAME_MESSAGE = (
    "Display name is not set. Your Garmin profile did not include a display name, so this "
    "request cannot be made."
)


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


def token_stamp() -> tuple[int, int] | None:
    """Changes when the saved token file does (e.g. the owner logged in again); None without a
    usable file (missing, refused or unreadable). Only looks at the file: no login, and no
    waiting for one in progress."""
    try:
        path = saved_token_file(token_dir())
    except (GarminAuthRequired, OSError):
        return None
    return None if path is None else _file_stamp(path)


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
            response_cache.clear()

        if token_file is None:
            logger.info("No saved Garmin tokens in %s", directory)
            raise GarminAuthRequired(f"No saved Garmin tokens in {directory}.")

        # Taken before login: if the owner replaces the file while we log in, the stamp is the
        # old file's and the next call logs in again. A rewrite by the library during login
        # only costs one extra login later.
        stamp = _file_stamp(token_file)
        garmin = Garmin()
        apply_api_impersonation(garmin)
        try:
            garmin.login(str(directory))
        except GarminConnectAuthenticationError as error:
            logger.info("Garmin rejected the saved tokens")
            raise GarminAuthRequired("Garmin rejected the saved tokens.") from error

        logger.info("Logged in to Garmin Connect from saved tokens")
        _client = garmin
        _client_stamp = stamp
        return garmin


IMPERSONATE_ENV = "GARMIN_API_IMPERSONATE"
# Chrome's TLS fingerprint; cookies discarded like the library's own API session, which rejects
# every cookie (garminconnect 0.3.22, client/__init__.py: `DefaultCookiePolicy(allowed_domains=
# [])`) so none collides with the Cookie header of its JWT_WEB fallback.
IMPERSONATE_OPTIONS: dict[str, Any] = {"impersonate": "chrome", "discard_cookies": True}


class _ImpersonatedSession(cffi_requests.Session):
    """curl_cffi session whose transport failures are `requests`' Timeout/ConnectionError.

    garminconnect 0.3.22 retries only `requests.ConnectionError`/`requests.Timeout`
    (api/_common.py `_handle_api_errors`, `_has_network_cause`), and curl_cffi 0.17.1's errors
    subclass neither. Mapped by curl_cffi's base class, not a list: `Session.request` turns every
    libcurl failure into a `CurlError` subclass (`code2error`), including `HTTPError` and
    `IncompleteRead` for HTTP/2, HTTP/3 and partial transfers. The session is built without
    `raise_for_status`, so `request()` never raises for a 4xx/5xx status: garminconnect reads
    `status_code` itself (client/transport.py `_run_request`).

    The timeout family becomes `requests.exceptions.Timeout`, every other curl error
    `requests.exceptions.ConnectionError`, chained to the original. curl errors that are also
    `ValueError` (`InvalidURL`, `InvalidSchema`: a bad request, not the network) and non-curl
    errors pass unchanged, so they are not retried.
    """

    def request(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().request(*args, **kwargs)
        except CurlError as error:
            if isinstance(error, ValueError):
                raise
            if isinstance(error, cffi_errors.Timeout):
                raise requests.exceptions.Timeout(str(error)) from error
            raise requests.exceptions.ConnectionError(str(error)) from error


def _cffi_session() -> Any:
    return _ImpersonatedSession(**IMPERSONATE_OPTIONS)


def apply_api_impersonation(garmin: Garmin) -> None:
    """With GARMIN_API_IMPERSONATE=1/true, send API calls through curl_cffi as Chrome (D8).

    Garmin can answer API calls from datacenter IPs with 403 because of plain `requests`' TLS
    fingerprint (python-garminconnect#444). Off by default: the owner's Mac does not need it.

    Relies on a private attribute of garminconnect 0.3.22: `Client._api_session`, the
    `requests.Session` that `Client._run_request` (client/transport.py) uses for every API call;
    login's SSO already uses curl_cffi on its own. If a library upgrade removes the attribute,
    this logs an error and raises RuntimeError instead of silently going back to plain requests.
    curl_cffi raises its own error classes, not `requests`'; the session re-raises every curl
    transport failure as `requests.exceptions.Timeout`/`ConnectionError` (chained, see
    `_ImpersonatedSession`), so the library still retries them with backoff and then wraps them
    in GarminConnectConnectionError, as with plain requests.
    """
    if os.environ.get(IMPERSONATE_ENV, "").strip().lower() not in ("1", "true"):
        return
    client = getattr(garmin, "client", None)
    if not hasattr(client, "_api_session"):
        logger.error(
            "%s is on, but garminconnect's Client has no _api_session (the hook was written "
            "for garminconnect 0.3.22); API impersonation cannot be applied",
            IMPERSONATE_ENV,
        )
        raise RuntimeError(
            f"{IMPERSONATE_ENV}: garminconnect Client._api_session is missing; "
            "the impersonation hook needs updating for this library version"
        )
    client._api_session = _cffi_session()
    logger.info("Garmin API calls use curl_cffi with Chrome impersonation")


def _drop_client(garmin: Garmin) -> None:
    global _client, _client_stamp
    with _client_lock:
        if _client is garmin:
            _client = None
            _client_stamp = None
            response_cache.clear()


def call(
    fn: str | Callable[..., Any], /, *args: Any, cache: CachePolicy = True, **kwargs: Any
) -> Any:
    """Call Garmin with the cached client: the single way tools reach Garmin.

    `fn` is a `Garmin` method name (`call("get_stats", day)`) or a callable that gets the client
    as its first argument (`call(lambda g, day: g.get_stats(day), day)`).

    `cache` is the caller's caching policy for a method called by name (callables are never
    cached): True (default) keeps the answer for 24 hours when every YYYY-MM-DD argument is at
    least 2 days before today, else (yesterday, today, future, no date) for 10 minutes; STABLE
    keeps it for 24 hours (answers that do not change: the activity type list); False does not
    cache. Only successful, non-empty answers are
    kept. The client is checked first, so a changed token file drops the cache before it is read.

    Raises GarminAuthRequired (chained to the library's error) when Garmin rejects the tokens,
    and drops the cached client so the next call logs in from the token file again. Raises
    GarminRateLimited (chained) on a rate limit, from the API call or from login, and keeps the
    client. The library's profile errors become GarminProfileUnavailable
    (`_PROFILE_FAILED_MESSAGE`, whatever its cause) or GarminNoDisplayName
    (`_NO_DISPLAY_NAME_MESSAGE`), both chained, keeping the client. Any other connection error
    during login (a 404 included) becomes GarminLoginFailed (chained). From the API call, raises
    GarminNotFound (chained) on HTTP 404 and GarminNoData (a GarminNotFound) on the library's
    "No data received from server" or a privacy-protected answer, keeping the client. Every
    other connection error from the API call becomes GarminUnavailable (chained) and keeps the
    client.
    """
    if cache not in (True, False, STABLE):
        raise ValueError(f"unknown cache policy {cache!r}")
    try:
        garmin = get_client()
    except GarminConnectTooManyRequestsError as error:
        logger.warning("Garmin rate limit during login: %s", error)
        raise GarminRateLimited(str(error)) from error
    except GarminConnectConnectionError as error:
        # A 404 during login is not "no such item": it is a login failure like any other.
        logger.warning("Garmin connection error during login: %s", error)
        raise GarminLoginFailed(str(error)) from error

    key = response_cache.key(fn, args, kwargs) if cache and isinstance(fn, str) else None
    if key is None:
        return _call_garmin(garmin, fn, args, kwargs)

    hit, found = response_cache.get(key)
    if hit:
        return found
    value = _call_garmin(garmin, fn, args, kwargs)
    if cache == STABLE:
        ttl = response_cache.STABLE_TTL_SECONDS
    else:
        ttl = response_cache.ttl_seconds(args, kwargs)
    response_cache.put(key, value, ttl, generation=found)
    return value


def _call_garmin(
    garmin: Garmin, fn: str | Callable[..., Any], args: tuple, kwargs: dict[str, Any]
) -> Any:
    """One API call with the library's errors mapped to the domain ones (see `call`)."""
    try:
        if isinstance(fn, str):
            return getattr(garmin, fn)(*args, **kwargs)
        return fn(garmin, *args, **kwargs)
    except GarminConnectAuthenticationError as error:
        if str(error) == _PRIVACY_PROTECTED_MESSAGE:
            raise GarminNoData() from error
        logger.info("Garmin rejected the tokens during an API call")
        _drop_client(garmin)
        raise GarminAuthRequired("Garmin no longer accepts the saved tokens.") from error
    except GarminConnectTooManyRequestsError as error:
        logger.warning("Garmin rate limit: %s", error)
        raise GarminRateLimited(str(error)) from error
    except GarminConnectNotFoundError as error:
        raise GarminNotFound() from error
    except GarminConnectConnectionError as error:
        if str(error) == _NO_DATA_MESSAGE:
            raise GarminNoData() from error
        if str(error) == _PROFILE_FAILED_MESSAGE:
            logger.warning("Garmin profile could not be loaded: %s", error.__cause__)
            raise GarminProfileUnavailable() from error
        if str(error) == _NO_DISPLAY_NAME_MESSAGE:
            logger.warning("Garmin profile has no display name")
            raise GarminNoDisplayName() from error
        logger.warning("Garmin connection error: %s", error)
        raise GarminUnavailable(str(error)) from error
