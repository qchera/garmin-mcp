"""Tests for garmin_mcp.login_cli: interactive login without leaking secrets."""

import pytest
from conftest import (
    EMAIL,
    FRESH_TOKENS,
    PASSWORD,
    STALE_TOKENS,
    FakeGarmin,
    FakeTokenClient,
    write_token_file,
)
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import token_file_path

from garmin_mcp import login_cli


def test_prompts_for_password_with_getpass_and_never_prints_it(token_dir, monkeypatch, capsys):
    monkeypatch.setenv("GARMIN_EMAIL", EMAIL)
    prompts = []

    def fake_getpass(prompt=""):
        prompts.append(prompt)
        return PASSWORD

    monkeypatch.setattr(login_cli.getpass, "getpass", fake_getpass)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("email must come from env"))

    login_cli.main()

    garmin = FakeGarmin.instances[0]
    assert prompts == ["Garmin password: "]
    assert garmin.kwargs["email"] == EMAIL
    assert garmin.kwargs["password"] == PASSWORD
    assert garmin.login_calls == [((), {})]
    assert garmin.client.dump_calls == [str(token_dir)]

    token_file = token_file_path(str(token_dir))
    out, err = capsys.readouterr()
    assert PASSWORD not in out + err
    assert EMAIL not in out + err
    assert out.strip() == f"Logged in. Tokens saved to {token_file}"


def test_reads_email_with_input_and_password_from_env(token_dir, monkeypatch, capsys):
    monkeypatch.setenv("GARMIN_PASSWORD", PASSWORD)
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return f"  {EMAIL}  "

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(login_cli.getpass, "getpass", lambda *_: pytest.fail("no getpass"))

    login_cli.main()

    garmin = FakeGarmin.instances[0]
    assert prompts == ["Garmin email: "]
    assert garmin.kwargs["email"] == EMAIL
    assert garmin.kwargs["password"] == PASSWORD
    out, err = capsys.readouterr()
    assert PASSWORD not in out + err


def test_mfa_prompt_reads_stripped_code(token_dir, credentials_env, monkeypatch):
    login_cli.main()

    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return " 123456 \n"

    monkeypatch.setattr("builtins.input", fake_input)
    assert FakeGarmin.instances[0].kwargs["prompt_mfa"]() == "123456"
    assert prompts == ["MFA code: "]


@pytest.mark.parametrize(
    "error_type",
    [
        GarminConnectAuthenticationError,
        GarminConnectTooManyRequestsError,
        GarminConnectConnectionError,
    ],
)
def test_login_error_exits_with_fixed_message_without_leaking_secrets(
    token_dir, credentials_env, capsys, error_type
):
    FakeGarmin.login_error = error_type(f"bad credentials for {EMAIL} / {PASSWORD}")

    with pytest.raises(SystemExit) as excinfo:
        login_cli.main()

    # SystemExit(<str>): Python prints the string to stderr and exits with status 1.
    message = excinfo.value.code
    assert isinstance(message, str)
    assert message.startswith("Login failed: ")
    assert PASSWORD not in message
    assert EMAIL not in message
    assert excinfo.value.__suppress_context__
    out, err = capsys.readouterr()
    assert PASSWORD not in out + err
    assert EMAIL not in out + err


# F1: the CLI must always do a credential login, never reuse saved tokens.
def test_ignores_existing_tokens_and_logs_in_with_credentials(token_dir, credentials_env):
    write_token_file(str(token_dir), STALE_TOKENS)

    login_cli.main()

    garmin = FakeGarmin.instances[0]
    # No tokenstore argument, and GARMINTOKENS gone, so the library has nothing to load.
    assert garmin.login_calls == [((), {})]
    assert garmin.login_tokenstores == [None]
    assert garmin.kwargs["email"] == EMAIL
    assert garmin.kwargs["password"] == PASSWORD


# F2: tokens are saved with the library's dump, and a failed dump is not hidden.
def test_saves_tokens_with_client_dump(token_dir, credentials_env, capsys):
    write_token_file(str(token_dir), STALE_TOKENS)

    login_cli.main()

    garmin = FakeGarmin.instances[0]
    assert garmin.client.dump_calls == [str(token_dir)]
    token_file = token_file_path(str(token_dir))
    assert token_file.read_text() == FRESH_TOKENS
    out, _err = capsys.readouterr()
    assert out.strip() == f"Logged in. Tokens saved to {token_file}"


def test_failed_dump_exits_even_with_stale_token_file(token_dir, credentials_env, capsys):
    write_token_file(str(token_dir), STALE_TOKENS)
    FakeGarmin.saves_tokens = False  # the library's own dump inside login() failed silently
    FakeTokenClient.dump_error = OSError(f"disk full while writing {PASSWORD}")

    with pytest.raises(SystemExit) as excinfo:
        login_cli.main()

    assert (
        excinfo.value.code == f"Login succeeded, but the tokens could not be saved to {token_dir}."
    )
    assert excinfo.value.__suppress_context__
    out, err = capsys.readouterr()
    assert "Logged in" not in out
    assert PASSWORD not in out + err
    assert token_file_path(str(token_dir)).read_text() == STALE_TOKENS


# F4: a GARMINTOKENS value pointing into another user's home is refused before any prompt.
def test_other_user_home_in_garmintokens_exits_before_prompting(
    tmp_path, monkeypatch, credentials_env, capsys
):
    # Unknown user: expanduser() leaves the path relative, so keep cwd inside tmp_path.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GARMINTOKENS", "~garmin-mcp-no-such-user/tokens")

    with pytest.raises(SystemExit) as excinfo:
        login_cli.main()

    assert excinfo.value.code == (
        "Login failed: GARMINTOKENS must not point into another user's home directory."
    )
    assert FakeGarmin.instances == []
    assert not (tmp_path / "~garmin-mcp-no-such-user").exists()


# R2-2: inline token JSON in GARMINTOKENS: exit before any prompt, create nothing, echo nothing.
def test_inline_token_json_in_garmintokens_exits_before_prompting(tmp_path, monkeypatch, capsys):
    inline = '{"di_token": "secret-inline-token", "di_refresh_token": "secret-refresh"}'
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("GARMINTOKENS", inline)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must exit before prompting"))
    monkeypatch.setattr(login_cli.getpass, "getpass", lambda *_: pytest.fail("no getpass"))
    before = sorted(p.name for p in tmp_path.iterdir())

    with pytest.raises(SystemExit) as excinfo:
        login_cli.main()

    message = excinfo.value.code
    assert isinstance(message, str)
    assert message.startswith("Login failed: GARMINTOKENS")
    assert "secret" not in message
    assert "di_token" not in message
    assert FakeGarmin.instances == []
    assert list(workdir.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    out, err = capsys.readouterr()
    assert "secret" not in out + err
