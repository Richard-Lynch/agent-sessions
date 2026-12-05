"""The MCP server (`ccs mcp`): a thin FastMCP wrapper over the same core functions as the CLI.

Spec §4.2 lists which operations agents get and §5 the guards. Interactive-only actions (attach,
the picker, `cc claude`, tabs) and the CLI-only overrides (`--force`, `--wait-idle`, `--fork`,
`rename`, `restart`, `keep`, `adopt`) are not here on purpose:

- `stop_session` acts only on sessions cc started (`~/.local/state/cc/started.json`) and never on
  a keepalive session, so the launcher cannot kill itself. There is no `confirm` argument: a flag
  the agent sets itself guards nothing (Fable 21).
- `send_message` goes through the send gate with no override: never a keepalive session, never one
  with a terminal attached, never a non-empty prompt.
- `resume_session` is bare and detached (same id, saved options), never a fork.
- `new_session` never attaches.

A core refusal reaches the agent as a tool error carrying its reason.
"""

from collections.abc import Callable
from functools import wraps

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from agent_sessions import __version__, core, keepalive
from agent_sessions.errors import CcError

server: FastMCP = FastMCP("agent-sessions")


def _guarded[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Turn a core refusal into a tool error with its reason (never a bare traceback)."""

    @wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except CcError as error:
            raise ToolError(str(error)) from error

    return run


def _started(result: core.NewResult) -> dict[str, object]:
    return {
        "id": result.session.id,
        "session_id": result.session.session_id,
        "name": result.session.name,
        "cwd": str(result.work_dir),
        "outcome": result.outcome,
        "phone_link": result.link,
        "notes": list(result.notes),
        "debug_log": str(result.debug_log),
    }


@server.tool
def version() -> str:
    """The installed agent-sessions version."""
    return __version__


@server.tool
@_guarded
def list_sessions(*, include_all: bool = False) -> dict[str, object]:
    """Every Claude Code session `claude agents --json` knows, with cc's normalised `state`.

    `state` is one of:

    - `idle`: healthy and waiting for its next message. Nothing is wrong; send it work.
    - `busy`: working on a turn. A message sent now is queued.
    - `waiting`: stopped at a permission prompt or a question; `peek` shows what it asks.
    - `shell`: in `!` shell mode; a message would run as a command, so none is sent.
    - `stopped`: not running, conversation kept; `resume_session` brings it back.
    - `dead`: its process went away (a reboot, a crash); `resume_session` brings it back.
    - `failed`: it exited with an error; `resume_session` retries.
    - `unknown`: Claude reported something cc does not recognise; `ccs doctor` lists it.

    `rc` is Remote Control's health (`ok` means the phone can reach it). Claude's own raw status
    words are left out on purpose: they do not mean what they say (an idle session reads
    `blocked`). `sources` says whether each source answered; an unreadable one gives an empty
    `sessions` list with the reason, never a silent empty list.
    """
    return core.list_sessions(core.Context.load(), include_all=include_all).as_dict(raw=False)


@server.tool
@_guarded
def new_session(  # ruff: ignore[too-many-arguments] one argument per `cc new` flag
    directory: str | None = None,
    prompt: str = "",
    name: str = "",
    *,
    permission: str | None = None,
    model: str | None = None,
    agent: str | None = None,
    effort: str | None = None,
    worktree: str = "",
    create_dir: bool = False,
    trust: bool = False,
) -> dict[str, object]:
    """Start a background Claude Code session with Remote Control on; never attaches.

    `directory` is a path, a repo name under `[new] code_dir`, `owner/repo` or a git URL (the
    config's detached default when omitted). The outcome is `RC connected` only when the bridge
    reported connected AND the phone link was printed; otherwise `RC pending`, with notes. Pass
    `trust=true` only when the user asked for a session in that directory: it pre-accepts
    Claude's workspace trust and records the folder in `~/.config/cc/trusted-dirs`.
    """
    request = core.NewRequest(
        dir=directory,
        prompt=prompt,
        name=name,
        detach=True,
        create_dir=create_dir,
        permission=permission,
        model=model,
        agent=agent,
        effort=effort,
        worktree=worktree,
        trust=trust,
    )
    return _started(core.new_session(core.Context.load(), request))


@server.tool
@_guarded
def resume_session(session: str, *, trust: bool = False) -> dict[str, object]:
    """Bring a stopped session back under the same id with its saved options (never a fork).

    A running session is reported as `already running`. Stopped sessions sharing a name are
    listed with their ids in the error; resume one by id. Its folder must be trusted or listed in
    trusted-dirs; pass `trust` when the user asked for this session (that is the approval).
    """
    return _started(core.resume_session(core.Context.load(), session, detach=True, trust=trust))


@server.tool
@_guarded
def stop_session(session: str) -> dict[str, object]:
    """Stop a background session cc started (`claude stop`; the conversation is kept).

    Refused for a keepalive session (use the CLI's `cc stop --force`), and for any session cc did
    not start itself: those are someone's terminal.
    """
    ctx = core.Context.load()
    target = core.resolve(session, core.read_sessions(ctx, include_all=False))
    entry = core.keepalive_entry(ctx, target)
    if entry is not None:
        who = target.name or target.id
        msg = f"{who} is the keepalive session {entry.key!r}; MCP never stops it"
        raise ToolError(msg)
    if not core.started_by_cc(ctx.paths, target):
        who = target.name or target.id
        msg = f"{who} was not started by cc; MCP only stops sessions cc started"
        raise ToolError(msg)
    stopped = core.stop_session(ctx, target.id)
    return {"id": stopped.id, "name": stopped.name, "stopped": True}


@server.tool
@_guarded
def peek(session: str, lines: int = 40) -> dict[str, object]:
    """A session's screen without attaching: the last `lines` rows and what the parser saw."""
    return core.peek(core.Context.load(), session, lines=lines).as_dict()


@server.tool
@_guarded
def send_message(session: str, text: str) -> dict[str, object]:
    """Deliver `text` to a session through the send gate (spec §9).

    Idle or busy only (claude queues mid-turn input), an EMPTY input box (never cleared),
    confirmed before returning. Never a keepalive session, never one with a terminal attached, no
    waiting: those overrides are CLI-only.
    """
    result = core.send_message(core.Context.load(), session, core.SendRequest(text=text))
    return {
        "id": result.session.id,
        "name": result.session.name,
        "confirmed_by": result.confirmed_by,
        "view_after": result.after.as_dict(),
    }


@server.tool
@_guarded
def heal_session(session: str) -> dict[str, object]:
    """Reconnect Remote Control (spec §5 ladder).

    Respawn when idle and unattached, else type `/remote-control` through the send gate. Healed
    only on a fresh heartbeat; otherwise the error says `cannot verify`.
    """
    result = core.heal_session(core.Context.load(), session)
    return {
        "id": result.session.id,
        "name": result.session.name,
        "step": result.step,
        "healed": result.healed,
        "evidence": result.evidence,
    }


@server.tool
@_guarded
def keepalive_status() -> dict[str, object]:
    """Each `[[keepalive]]` entry: its key, name, binding and whether supervision is paused."""
    ctx = core.Context.load()
    bindings = keepalive.read_bindings(ctx.paths)
    return {
        "entries": [
            {
                "key": entry.key,
                "name": entry.name,
                "bound_to": bindings[entry.key].id if entry.key in bindings else None,
                "paused": keepalive.is_paused(ctx.paths, entry.key),
            }
            for entry in ctx.config.keepalive
        ]
    }
