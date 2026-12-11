"""One-time interactive login in a terminal (`garmin-mcp-login`).

Future responsibility: read the email from GARMIN_EMAIL, the password from GARMIN_PASSWORD or
`getpass` (no echo), prompt for the MFA code when Garmin asks for it, and save the tokens to
the GARMINTOKENS directory (default ~/.garminconnect) with file mode 600.
"""


def main() -> None:
    """Log in to Garmin Connect interactively and save the tokens."""
    raise NotImplementedError("not implemented yet")
