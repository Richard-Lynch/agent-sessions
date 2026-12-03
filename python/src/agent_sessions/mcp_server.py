"""The MCP server: a thin FastMCP wrapper over the same core functions as the CLI."""

from fastmcp import FastMCP

from agent_sessions import __version__

server: FastMCP = FastMCP("agent-sessions")


@server.tool
def version() -> str:
    """The installed agent-sessions version."""
    return __version__
