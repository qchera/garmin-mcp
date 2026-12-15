"""Tests for garmin_mcp.auth: token-only login, caching and error mapping."""

import pytest
from conftest import FakeGarmin
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import token_file_path

from garmin_mcp import auth


def write_tokens(directory):
    token_file = token_file_path(str(directory))
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text("{}")


def test_missing_token_file_raises_without_calling_login(token_dir):
    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.get_client()

    assert "garmin-mcp-login" in str(excinfo.value)
    assert FakeGarmin.total_login_calls() == 0


def test_symlinked_token_dir_raises_without_calling_login(tmp_path, monkeypatch):
    real = tmp_path / "real-tokens"
    write_tokens(real)
    link = tmp_path / "linked-tokens"
    link.symlink_to(real)
    monkeypatch.setenv("GARMINTOKENS", str(link))

    with pytest.raises(auth.GarminAuthRequired):
        auth.get_client()

    assert FakeGarmin.total_login_calls() == 0


def test_logs_in_from_tokens_once_and_caches_client(token_dir):
    write_tokens(token_dir)

    first = auth.get_client()
    second = auth.get_client()

    assert first is second
    assert len(FakeGarmin.instances) == 1
    assert first.login_calls == [((str(token_dir),), {})]


def test_client_is_built_without_credentials_or_prompt(token_dir):
    write_tokens(token_dir)

    client = auth.get_client()

    assert client.args == ()
    for key in ("email", "password", "prompt_mfa"):
        assert client.kwargs.get(key) is None


def test_authentication_error_becomes_auth_required(token_dir):
    write_tokens(token_dir)
    original = GarminConnectAuthenticationError("token rejected")
    FakeGarmin.login_error = original

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.get_client()

    assert excinfo.value.__cause__ is original
    assert "garmin-mcp-login" in str(excinfo.value)


def test_failed_login_is_not_cached(token_dir):
    write_tokens(token_dir)
    FakeGarmin.login_error = GarminConnectAuthenticationError("token rejected")
    with pytest.raises(auth.GarminAuthRequired):
        auth.get_client()

    FakeGarmin.login_error = None
    client = auth.get_client()

    assert client is FakeGarmin.instances[-1]
    assert FakeGarmin.total_login_calls() == 2


@pytest.mark.parametrize(
    "error",
    [
        GarminConnectTooManyRequestsError("slow down"),
        GarminConnectConnectionError("network down"),
    ],
)
def test_rate_limit_and_connection_errors_propagate_unchanged(token_dir, error):
    write_tokens(token_dir)
    FakeGarmin.login_error = error

    with pytest.raises(type(error)) as excinfo:
        auth.get_client()

    assert excinfo.value is error


def test_token_dir_defaults_to_home_garminconnect(isolated_env):
    assert auth.token_dir() == isolated_env / ".garminconnect"


def test_garmintokens_is_respected_and_tilde_expanded(isolated_env, monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "~/custom-tokens")
    directory = isolated_env / "custom-tokens"
    write_tokens(directory)

    assert auth.token_dir() == directory
    client = auth.get_client()

    assert client.login_calls == [((str(directory),), {})]


def replace_tokens(directory):
    """Write a new token file the way the library's dump does: a new file replaces the old one."""
    token_file = token_file_path(str(directory))
    replacement = token_file.with_name("replacement.tmp")
    replacement.write_text('{"di_token": "new"}')
    replacement.replace(token_file)


# F3a: one entry point for API calls that maps token rejection to GarminAuthRequired.
def test_call_by_name_passes_arguments_and_returns_result(token_dir):
    write_tokens(token_dir)

    result = auth.call("get_stats", "2026-01-01", detail=True)

    assert result["args"] == ("2026-01-01",)
    assert result["kwargs"] == {"detail": True}
    assert result["instance"] is auth.get_client()


def test_call_with_callable_receives_client(token_dir):
    write_tokens(token_dir)

    result = auth.call(lambda garmin, day: garmin.get_stats(day), "2026-01-01")

    assert result["args"] == ("2026-01-01",)


def test_call_maps_auth_error_and_drops_cached_client(token_dir):
    write_tokens(token_dir)
    original = GarminConnectAuthenticationError("401 Unauthorized")
    FakeGarmin.api_error = original

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert excinfo.value.__cause__ is original
    assert "garmin-mcp-login" in str(excinfo.value)
    FakeGarmin.api_error = None
    auth.call("get_stats", "2026-01-01")
    assert len(FakeGarmin.instances) == 2


def test_call_maps_rate_limit_and_keeps_client(token_dir):
    write_tokens(token_dir)
    original = GarminConnectTooManyRequestsError("slow down")
    FakeGarmin.api_error = original

    with pytest.raises(auth.GarminRateLimited) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert excinfo.value.__cause__ is original
    FakeGarmin.api_error = None
    auth.call("get_stats", "2026-01-01")
    assert len(FakeGarmin.instances) == 1


def test_call_maps_rate_limit_during_login(token_dir):
    """get_client() lets the library error through; call() still turns it into the domain one."""
    write_tokens(token_dir)
    original = GarminConnectTooManyRequestsError("slow down")
    FakeGarmin.login_error = original

    with pytest.raises(auth.GarminRateLimited) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert excinfo.value.__cause__ is original


def test_call_maps_connection_errors_to_unavailable_and_keeps_client(token_dir):
    write_tokens(token_dir)
    error = GarminConnectConnectionError("500 Server Error")
    FakeGarmin.api_error = error

    with pytest.raises(auth.GarminUnavailable) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert not isinstance(excinfo.value, auth.GarminNotFound)
    assert excinfo.value.__cause__ is error
    FakeGarmin.api_error = None
    auth.call("get_stats", "2026-01-01")
    assert len(FakeGarmin.instances) == 1


def test_call_maps_not_found_and_keeps_client(token_dir):
    write_tokens(token_dir)
    original = GarminConnectNotFoundError("404 Not Found")
    FakeGarmin.api_error = original

    with pytest.raises(auth.GarminNotFound) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert excinfo.value.__cause__ is original
    FakeGarmin.api_error = None
    auth.call("get_stats", "2026-01-01")
    assert len(FakeGarmin.instances) == 1


# F3b: a token file replaced after login (the owner logged in again) replaces the client.
def test_call_maps_no_data_to_no_data_and_keeps_client(token_dir):
    write_tokens(token_dir)
    original = GarminConnectConnectionError("No data received from server")
    FakeGarmin.api_error = original

    with pytest.raises(auth.GarminNoData) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert isinstance(excinfo.value, auth.GarminNotFound)
    assert excinfo.value.item is None
    assert excinfo.value.__cause__ is original
    FakeGarmin.api_error = None
    auth.call("get_stats", "2026-01-01")
    assert len(FakeGarmin.instances) == 1


def test_get_client_logs_in_again_when_token_file_changes(token_dir):
    write_tokens(token_dir)
    first = auth.get_client()

    replace_tokens(token_dir)
    second = auth.get_client()

    assert second is not first
    assert second.login_calls == [((str(token_dir),), {})]
    assert auth.get_client() is second


def test_get_client_raises_when_token_file_removed_after_login(token_dir):
    write_tokens(token_dir)
    auth.get_client()

    token_file_path(str(token_dir)).unlink()

    with pytest.raises(auth.GarminAuthRequired):
        auth.get_client()


# F4: `~otheruser` values are refused before expanduser() hides them from the library's guard.
@pytest.mark.parametrize("value", ["~root/tokens", "~root", "~garmin-mcp-no-such-user/tokens"])
def test_token_dir_refuses_other_users_home(monkeypatch, value):
    monkeypatch.setenv("GARMINTOKENS", value)

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.token_dir()

    assert "another user's home" in str(excinfo.value)


def test_get_client_refuses_other_users_home_without_login(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "~root/tokens")

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.get_client()

    assert "another user's home" in str(excinfo.value)
    assert FakeGarmin.instances == []


# R2-1: the fingerprint is taken before login, so a file replaced during login is noticed.
def test_get_client_logs_in_again_when_token_file_replaced_during_login(token_dir, monkeypatch):
    write_tokens(token_dir)
    FakeGarmin.saves_tokens = False
    original_login = FakeGarmin.login
    replaced = []

    def login_then_owner_replaces_file(self, *args, **kwargs):
        original_login(self, *args, **kwargs)
        if not replaced:
            # The owner ran garmin-mcp-login while this login held the old tokens.
            replace_tokens(token_dir)
            replaced.append(True)

    monkeypatch.setattr(FakeGarmin, "login", login_then_owner_replaces_file)

    first = auth.get_client()
    second = auth.get_client()

    assert second is not first
    assert FakeGarmin.total_login_calls() == 2
    assert auth.get_client() is second


# R2-2: inline token JSON in GARMINTOKENS is refused without echoing it.
INLINE_TOKENS = '{"di_token": "secret-inline-token", "di_refresh_token": "secret-refresh"}'


@pytest.mark.parametrize(
    "value",
    [INLINE_TOKENS, f"  {INLINE_TOKENS}", '[{"di_token": "x"}]'],
    ids=["object", "leading-space", "array"],
)
def test_token_dir_refuses_inline_token_json_without_echoing_it(monkeypatch, value):
    monkeypatch.setenv("GARMINTOKENS", value)

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.token_dir()

    message = str(excinfo.value)
    assert "GARMINTOKENS" in message
    assert value.strip() not in message
    assert "secret" not in message
    assert "di_token" not in message


def test_get_client_refuses_inline_token_json_without_login(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", INLINE_TOKENS)

    with pytest.raises(auth.GarminAuthRequired) as excinfo:
        auth.get_client()

    assert "secret" not in str(excinfo.value)
    assert FakeGarmin.instances == []


# R2-1: a 404 during login is not "no such item": only the API call's 404 is GarminNotFound.
# R1-1: any connection error during login (a 404 or "No data received" included) is a login
# failure, not GarminUnavailable: per-day loops catch that one and would log in once per day.
@pytest.mark.parametrize(
    "original",
    [
        GarminConnectNotFoundError("404 Not Found"),
        GarminConnectConnectionError("No data received from server"),
        GarminConnectConnectionError("network down"),
    ],
)
def test_call_maps_connection_errors_during_login_to_login_failed(token_dir, original):
    write_tokens(token_dir)
    FakeGarmin.login_error = original

    with pytest.raises(auth.GarminLoginFailed) as excinfo:
        auth.call("get_stats", "2026-01-01")

    assert not isinstance(excinfo.value, auth.GarminNotFound | auth.GarminUnavailable)
    assert excinfo.value.__cause__ is original


def test_token_stamp_of_an_unreadable_directory_is_none(token_dir):
    write_tokens(token_dir)
    stamp = auth.token_stamp()
    token_dir.chmod(0)
    try:
        assert auth.token_stamp() is None
    finally:
        token_dir.chmod(0o700)
    assert auth.token_stamp() == stamp is not None


def test_token_stamp_of_a_file_that_vanishes_meanwhile_is_none(token_dir, monkeypatch):
    monkeypatch.setattr(auth, "saved_token_file", lambda directory: directory / "gone.json")

    assert auth.token_stamp() is None
