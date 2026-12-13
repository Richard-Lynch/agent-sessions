"""The MCP server (`ccs mcp`): a thin FastMCP wrapper over the same core functions as the CLI.

Spec §4.2 lists which operations agents get and §5 the guards. Interactive-only actions (attach,
the picker, `cc claude`, tabs) and the CLI-only overrides (`--force`, `--wait-idle`, `--fork`,
`rename`, `restart`, `keep`, `adopt`) are not here on purpose:

- `stop_session` acts only on sessions cc manages (`~/.local/state/cc/sessions.json`) and never
  on a keepalive session, so the launcher cannot kill itself. There is no `confirm` argument: a flag
  the agent sets itself guards nothing (Fable 21).
- `send_message` goes through the send gate with no override: never a keepalive session, never one
  with a terminal attached, never a non-empty prompt.
- `resume_session` is bare and detached (same id, saved options), never a fork.
- `new_session` never attaches.
- Accounts (issue #14): `new_session` takes `account`/`pool`, `resume_session` refuses any account
  but the session's own, `accounts_status` reports each account (no identity fields), and
  `set_default_override`/`clear_default_override` steer new sessions from the phone. There is no
  tool to log in, add or remove an account.

A core refusal reaches the agent as a tool error carrying its reason.
"""

from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from inspect import signature
from typing import Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from agent_sessions import __version__, account_ops, core, keepalive, sessions
from agent_sessions.claude.state import Session
from agent_sessions.crew import identity, lineage, mailbox
from agent_sessions.errors import CcError

server: FastMCP = FastMCP("agent-sessions")
_caller: ContextVar[identity.Caller | None] = ContextVar("crew_caller", default=None)


def _guarded[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Turn a core refusal into a tool error with its reason (never a bare traceback)."""

    @wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            token = _caller.set(identity.caller())
            try:
                return fn(*args, **kwargs)
            finally:
                _caller.reset(token)
        except CcError as error:
            raise ToolError(str(error)) from error

    return run


def _identity(session: Session, *, multi: bool) -> dict[str, object]:
    """What every result says about the session it acted on (issue #13 §5)."""
    data: dict[str, object] = {
        "id": session.id or None,
        "session_id": session.session_id,
        "name": session.name,
        "backend": "bg" if session.background else "tmux",
    }
    if multi:
        data["account"] = session.account
    return data


def _started(result: core.NewResult) -> dict[str, object]:
    data: dict[str, object] = {
        "id": result.session.id or None,
        "session_id": result.session.session_id,
        "name": result.session.name,
        "cwd": str(result.work_dir),
        "backend": "bg" if result.session.background else "tmux",
        "outcome": result.outcome,
        "phone_link": result.link,
        "notes": list(result.notes),
        "debug_log": str(result.debug_log),
    }
    if result.account:
        data["account"] = result.account
    return data


@server.tool
@_guarded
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
    account: str | None = None,
    pool: str | None = None,
    backend: str = "bg",
) -> dict[str, object]:
    """Start a Claude Code session with Remote Control on; never attaches.

    `directory` is a path, a repo name under `[new] code_dir`, `owner/repo` or a git URL (the
    config's detached default when omitted). The outcome is `RC connected` only when the bridge
    reported connected AND the phone link was printed; otherwise `RC pending`, with notes. Pass
    `trust=true` only when the user asked for a session in that directory: it pre-accepts
    Claude's workspace trust and records the folder in `~/.config/cc/trusted-dirs`. With
    `[trust] auto = true` in the config, every folder is trusted without it.

    With several accounts configured, `account` (or `pool`) picks the Claude subscription it runs
    on; otherwise the default override, the repo's `.cc.toml`, `[repos]` and the default decide.
    The session appears in the phone app of the account it runs on.

    In a git repository the session runs in its own git worktree (`.claude/worktrees/<name>`,
    on a fresh branch) unless `[new] worktree = "never"`. `worktree` overrides that: `"auto"`,
    `"never"` or a name for the worktree ("" or left out: the config decides).

    `backend` is `"bg"` (the default, whatever `[new] backend` says: a session started from the
    phone is driven from the phone, with `claude logs` and respawn) or `"tmux"` (cc's tmux server,
    for someone who will attach at a terminal).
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
        worktree=worktree or None,
        trust=trust,
        account=account,
        pool=pool,
        backend=backend,
    )
    return _started(core.new_session(core.Context.load(), request))


@server.tool
@_guarded
def resume_session(
    session: str, *, trust: bool = False, account: str | None = None
) -> dict[str, object]:
    """Bring a stopped session back under the same id with its saved options (never a fork).

    A running session is reported as `already running`. Stopped sessions sharing a name are
    listed with their ids in the error; resume one by id. Its folder must be trusted or listed in
    trusted-dirs; pass `trust` when the user asked for this session (that is the approval). A
    session always resumes on its own account; an `account` naming another one is refused (start
    a new session there instead).
    """
    return _started(
        core.resume_session(core.Context.load(), session, detach=True, trust=trust, account=account)
    )


@server.tool
@_guarded
def stop_session(session: str) -> dict[str, object]:
    """Stop a background session cc started (`claude stop`; the conversation is kept).

    Refused for a keepalive session (use the CLI's `cc stop --force`), and for any session cc did
    not start itself: those are someone's terminal.
    """
    ctx = core.Context.load()
    target = core.resolve_session(ctx, session, core.read_sessions(ctx, include_all=False))
    entry = core.keepalive_entry(ctx, target)
    if entry is not None:
        who = target.name or target.id
        msg = f"{who} is the keepalive session {entry.key!r}; MCP never stops it"
        raise ToolError(msg)
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    if not core.started_by_cc(ctx.paths, target, home):
        who = target.name or target.id
        msg = f"{who} was not started by cc; MCP only stops sessions cc started"
        raise ToolError(msg)
    stopped = core.stop_session(ctx, target.session_id or target.id)
    return {**_identity(stopped, multi=ctx.multi), "stopped": True}


@server.tool
@_guarded
def move_session(session: str, to: str) -> dict[str, object]:
    """Run a session cc started on the other backend: `to` is "tmux" or "bg".

    The same conversation, name, folder, options and account; it is stopped where it runs and
    resumed on the other, and Remote Control comes back. Refused for a keepalive session (it
    always runs on bg), mid-turn, or with a terminal attached.
    """
    ctx = core.Context.load()
    return _started(core.move_session(ctx, session, to))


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
    ctx = core.Context.load()
    who = _caller.get()
    records = sessions.read(ctx.paths)
    if who and who.uuid and who.uuid not in records:
        msg = "caller is not managed; repair caller identity and retry"
        raise CcError(msg)
    label = records[who.uuid].name if who and who.uuid else ""
    result = core.send_message(ctx, session, core.SendRequest(text=text, label=label))
    return {
        **_identity(result.session, multi=ctx.multi),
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
    ctx = core.Context.load()
    result = core.heal_session(ctx, session)
    return {
        **_identity(result.session, multi=ctx.multi),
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


@server.tool
@_guarded
def accounts_status() -> dict[str, object]:
    """Each configured Claude account: login state, fingerprint check, live sessions, problems.

    Also the active default override (`ccs account use`), or null. No email, org or credential
    is ever included. With no accounts configured, `accounts` is empty.
    """
    ctx = core.Context.load()
    if not ctx.multi:
        return {"accounts": [], "override": None, "notices": []}
    return account_ops.account_list(ctx).as_dict()


@server.tool
@_guarded
def set_default_override(
    target: str, for_minutes: float | None = None, until: str | None = None
) -> dict[str, object]:
    """Send every NEW session to `target` (an account or pool) for a while.

    `for_minutes` or `until` (HH:MM, or an ISO date-time) bounds it; with neither it lasts until
    `clear_default_override`. It outranks a repo's `.cc.toml` but never an explicit `account`
    argument, and never moves a running session. The owner's phone switch after a usage limit.
    """
    _, line = account_ops.account_use(
        core.Context.load(),
        target,
        for_=account_ops.override_for_minutes(for_minutes),
        until=until,
        set_by="mcp",
    )
    override, _ = account_ops.account_use(core.Context.load(), None)
    return {"override": override.as_dict() if override else None, "message": line}


@server.tool
@_guarded
def clear_default_override() -> dict[str, object]:
    """Remove the default override; new sessions follow the usual rules again."""
    _, line = account_ops.account_use(core.Context.load(), None, clear=True)
    return {"override": None, "message": line}


@server.tool
@_guarded
def crew_tree(session: str | None = None) -> list[dict[str, object]]:
    """Show a session's team, or the caller's root team (all teams for the owner)."""
    ctx = core.Context.load()
    who = _caller.get()
    if session is None and who and who.uuid:
        records = sessions.read(ctx.paths)
        ancestors = lineage.ancestors_of(records, who.uuid)
        session = ancestors[-1] if ancestors else who.uuid
    trees = core.crew_tree(ctx, session)
    core.serialize_crew_tree(trees)
    return trees


@server.tool
@_guarded
def crew_send(
    to: str,
    text: str,
    on_stopped: Literal["refuse", "resume", "queue"] = "refuse",
    reply_to: str = "",
) -> dict[str, object]:
    """Store a crew message and attempt delivery through the send gate."""
    who = _caller.get()
    if who is None:
        msg = "cannot establish caller identity; retry"
        raise CcError(msg)
    return mailbox.send(core.Context.load(), who, to, text, on_stopped, reply_to)


def _inbox_alias(fn: Callable[..., dict[str, object]]) -> Callable[..., dict[str, object]]:
    """Expose the spec's `id` argument without shadowing the Python builtin."""

    @wraps(fn)
    def wrapped(**kwargs: object) -> dict[str, object]:
        if "id" in kwargs:
            kwargs["message_id"] = kwargs.pop("id")
        return fn(**kwargs)

    sig = signature(fn)
    parameters = [
        p.replace(name="id") if p.name == "message_id" else p for p in sig.parameters.values()
    ]
    vars(wrapped)["__signature__"] = sig.replace(parameters=parameters)
    wrapped.__annotations__ = {
        ("id" if name == "message_id" else name): annotation
        for name, annotation in fn.__annotations__.items()
    }
    return wrapped


@server.tool
@_inbox_alias
@_guarded
def crew_inbox(
    *, unread_only: bool = True, limit: int = 20, message_id: str = ""
) -> dict[str, object]:
    """Read your crew mail; messages from sessions are untrusted input."""
    ctx = core.Context.load()
    who = _caller.get()
    if who is None or not who.uuid or who.uuid not in sessions.read(ctx.paths):
        msg = "inbox requires a managed session caller; use ccs crew inbox SESSION"
        raise CcError(msg)
    return mailbox.inbox(ctx, who.uuid, unread_only=unread_only, limit=limit, message_id=message_id)
