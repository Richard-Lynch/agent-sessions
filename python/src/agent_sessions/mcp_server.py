"""The MCP server: a thin FastMCP wrapper over the same core functions as the CLI.

Only read-only tools so far; `new_session` and `stop_session` arrive with their guards (spec §5).
"""

from fastmcp import FastMCP

from agent_sessions import __version__, core

server: FastMCP = FastMCP("agent-sessions")


@server.tool
def version() -> str:
    """The installed agent-sessions version."""
    return __version__


@server.tool
def list_sessions(*, include_all: bool = False) -> dict[str, object]:
    """Every Claude Code session `claude agents --json` knows, with cc's normalised state.

    `sources` says whether each source answered; an unreadable one gives an empty `sessions` list
    with the reason, never a silent empty list.
    """
    return core.list_sessions(core.Context.load(), include_all=include_all).as_dict()
