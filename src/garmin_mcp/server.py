"""MCP server entry point.

Future responsibility: create the `MCPServer` instance (`from mcp.server import MCPServer`),
register the read-only tools from `garmin_mcp.tools`, and run it over stdio.

Logging goes to stderr only: stdout is the MCP protocol channel, and anything printed there
breaks the client connection.
"""


def main() -> None:
    """Run the MCP server over stdio."""
    raise NotImplementedError("not implemented yet")
