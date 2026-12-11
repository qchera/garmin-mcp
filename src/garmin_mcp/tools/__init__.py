"""Read-only MCP tools for Garmin Connect, grouped by domain.

Tool functions are plain Python, independent of the MCP SDK; `server.py` registers them.
"""


class InvalidArgument(ValueError):
    """A tool argument the model can correct; its message is shown to the model."""
