"""The MCP server: a thin FastMCP wrapper over the same core functions as the CLI.

`new_session`, `stop_session` and the keepalive guards arrive with PR 5 (spec §5).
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


@server.tool
def peek(session: str, lines: int = 40) -> dict[str, object]:
    """A session's screen without attaching: the last `lines` rows and what the parser saw."""
    return core.peek(core.Context.load(), session, lines=lines).as_dict()


@server.tool
def send_message(session: str, text: str) -> dict[str, object]:
    """Deliver `text` to a session through the send gate (spec §9).

    Idle or busy only, an empty input box, confirmed before returning. Never a keepalive session,
    never with a terminal attached, no waiting (those are CLI-only overrides).
    """
    result = core.send_message(core.Context.load(), session, core.SendRequest(text=text))
    return {
        "id": result.session.id,
        "name": result.session.name,
        "confirmed_by": result.confirmed_by,
        "view_after": result.after.as_dict(),
    }
