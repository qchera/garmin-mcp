"""Garmin Connect client creation for the server.

Future responsibility: `get_client()` builds a `garminconnect.Garmin` client logged in from
saved tokens only (the token directory from GARMINTOKENS, default ~/.garminconnect). It never
asks for a password. Missing or expired tokens raise a clear error telling the user to run
`garmin-mcp-login` in a terminal.
"""
