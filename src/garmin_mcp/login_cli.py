"""One-time interactive login in a terminal (`garmin-mcp-login`).

Reads the email from GARMIN_EMAIL (or prompts), the password from GARMIN_PASSWORD or `getpass`
(no echo), prompts for the MFA code when Garmin asks for it, and saves the tokens to the
GARMINTOKENS directory (default ~/.garminconnect). It always logs in with the credentials, even
when a token file already exists (switching accounts, checking a new password), and replaces
that file. The library writes the file with mode 600 in a directory with mode 700. Never prints
the password, the tokens or the account's name or email.
"""

import getpass
import os

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.client import token_file_path

from garmin_mcp.auth import GarminAuthRequired, token_dir


def main() -> None:
    """Log in to Garmin Connect interactively and save the tokens."""
    # SystemExit(<message>) prints the message to stderr and exits with code 1. Fixed messages
    # and `from None`: the library's exception text is not echoed.
    try:
        directory = token_dir()
    except GarminAuthRequired as error:
        # `reason` is one of token_dir()'s fixed messages; it never contains the value.
        raise SystemExit(f"Login failed: {error.reason}") from None
    # Garmin.login() without a tokenstore falls back to GARMINTOKENS and would reuse the saved
    # tokens instead of the credentials. The directory is resolved, so drop the variable.
    os.environ.pop("GARMINTOKENS", None)

    email = os.environ.get("GARMIN_EMAIL") or input("Garmin email: ").strip()
    password = os.environ.get("GARMIN_PASSWORD") or getpass.getpass("Garmin password: ")

    garmin = Garmin(
        email=email,
        password=password,
        prompt_mfa=lambda: input("MFA code: ").strip(),
    )
    try:
        garmin.login()
    except GarminConnectAuthenticationError:
        raise SystemExit("Login failed: Garmin rejected the email, password or MFA code.") from None
    except GarminConnectTooManyRequestsError:
        raise SystemExit(
            "Login failed: too many login attempts. Wait a few minutes and try again."
        ) from None
    except GarminConnectConnectionError:
        raise SystemExit("Login failed: could not reach Garmin Connect. Try again later.") from None

    # Saved here, not by login(tokenstore): login() would load existing tokens first and it
    # suppresses errors while saving. dump() writes the file 0600 in a 0700 directory; it raises
    # ValueError for a refused path (symlink) and OSError for a failed write.
    try:
        garmin.client.dump(str(directory))
        token_file = token_file_path(str(directory))
    except (OSError, ValueError):
        raise SystemExit(
            f"Login succeeded, but the tokens could not be saved to {directory}."
        ) from None

    print(f"Logged in. Tokens saved to {token_file}")
