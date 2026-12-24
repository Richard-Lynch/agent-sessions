"""The `ccs` command line: a thin Typer wrapper over `agent_sessions.core`.

`ccs` alone (or `ccs DIR`) is `ccs new` in that directory, attached. Interactive-only actions
(attach, `ccs claude`) exec `claude` and need a terminal; everything else prints and exits.
"""

import json
import os
import shlex
import shutil
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

import typer
from typer.core import TyperGroup

from agent_sessions import (
    __version__,
    account_ops,
    account_remove,
    accounts,
    aliases,
    core,
    foreground,
    heavy,
    picker,
    picker_keys,
    recovery,
    registry,
    root_options,
    sessions,
    shell_init,
    tab,
    title,
    usage,
)
from agent_sessions._output import _started
from agent_sessions.claude import process, tmux
from agent_sessions.claude.screen import ansi
from agent_sessions.config import PickerConfig, load_config
from agent_sessions.crew import access, approvals, escalation, identity, mailbox, results, rooms
from agent_sessions.errors import (
    CcError,
    NotConfirmedError,
    SourceUnreadableError,
    StartUnknownError,
)

EXIT_ERROR = 1
EXIT_UNREADABLE = 2
EXIT_PROBLEMS = 3
EXIT_START_UNKNOWN = 4  # not 2: `new` and `resume` already exit 2 when nothing was started


def _looks_like_dir(word: str) -> bool:
    return not word.startswith("-") and (
        "/" in word or word in {".", "..", "~"} or Path(word).expanduser().exists()
    )


WORKTREE_OR_NOT = "--worktree and --no-worktree cannot be combined; pass one"


def rewrite_argv(argv: list[str], commands: frozenset[str]) -> list[str]:
    """`ccs [top-level options] DIR …` becomes `ccs [options] new DIR …` when DIR is not a command.

    So `cc ~/code/x` opens a session there and `cc -d ~/code/x -n t1` starts one detached. Anything
    that already names a command, or starts with an unknown option, is left alone.
    """
    at = root_options.scan(argv).command
    if at < len(argv) and argv[at] not in commands and _looks_like_dir(argv[at]):
        return [*argv[:at], "new", *argv[at:]]
    return argv


app = typer.Typer(
    name="ccs",
    help="Run, list, attach to and supervise Claude Code sessions.",
    invoke_without_command=True,
    add_completion=True,
)


def _print_version(*, value: bool) -> None:
    if value:
        typer.echo(f"ccs {__version__}")
        raise typer.Exit


@contextmanager
def _reporting() -> Generator[None]:
    """Turn a core error into `error: …` on stderr and an exit status."""
    try:
        yield
    except StartUnknownError as error:  # the message is headed START UNKNOWN
        typer.echo(str(error), err=True)
        raise typer.Exit(EXIT_START_UNKNOWN) from error
    except SourceUnreadableError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(EXIT_UNREADABLE) from error
    except NotConfirmedError as error:
        typer.echo(f"not confirmed: {error}", err=True)
        raise typer.Exit(EXIT_PROBLEMS) from error
    except CcError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(EXIT_ERROR) from error


def _load(own: str | None = None) -> core.Context:
    """The Context of a command about sessions: with a root `--account`, only that account's.

    `own` is the command's own `--account`, which wins over the root one.
    """
    context = core.Context.load()
    account = root_options.current().account
    return replace(context, only=own or account) if account else context


def _has_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _colour_out() -> bool:
    """Whether stdout takes colour: a terminal, and no `NO_COLOR` (https://no-color.org)."""
    return sys.stdout.isatty() and not core.clean_env().get("NO_COLOR")


def _exec(argv: list[str]) -> None:
    """Replace this process with `argv` (tests swap this out)."""
    sys.stdout.flush()
    os.execv(argv[0], argv)


def _execve(argv: list[str], env: dict[str, str]) -> None:
    """Replace this process with `argv` in `env` (an account's; tests swap this out)."""
    sys.stdout.flush()
    os.execve(argv[0], argv, env)


def _exec_in(argv: list[str], env: dict[str, str] | None) -> None:
    """`_exec` with no `[accounts]` (unchanged since 0.1), else `_execve` in the account's env."""
    if env is None:
        _exec(argv)
    else:
        _execve(argv, env)


def _run_attached(argv: list[str], env: dict[str, str] | None) -> int:
    """Run `claude attach` as a child in this terminal; its exit status (tests swap this out).

    Claude's detach (Ctrl+Z on the session screen) makes it exit 0. The child runs as a foreground
    job of its own (`foreground.run`): Ctrl+C and Ctrl+Z reach only it, so ccs never dies of the
    SIGINT nor is suspended with it, and a client that suspends itself is ended (`SUSPENDED`).
    """
    if not _tmux_attach(argv):  # a bg session's claude: it sets no title of its own
        return foreground.run(argv, env)
    with title.kept(sys.stdout):  # tmux's `set-titles` names the tab; it never gives it back
        return foreground.run(argv, env)


def _left_on_purpose(status: int) -> bool:
    """A way out of `claude attach` (issue #62): a detach, a Ctrl+C, or a suspended client."""
    return status in (0, foreground.SUSPENDED) or foreground.left_by_ctrl_c(status)


def _with_view(target: core.AttachTarget) -> dict[str, str] | None:
    """The client's environment; a tmux client run with the view on also carries LEAVE_VIEW_ENV.

    That variable is what makes Shift+Ctrl+Z end the tmux client with status 211 (see
    `tmux.LEAVE_VIEW_STATUS`): only the clients ccs runs with the view on have it, so the keys are
    a plain detach for every other client of the same server, whatever ccs set last. ccs's own
    environment never has it (`process.forget_leave_marker` runs first thing in `entry`), so
    neither does anything it starts, an explicit `target.env` included.
    """
    if not _tmux_attach(target.argv):
        return target.env
    env = process.ambient_env() if target.env is None else target.env
    return {**env, tmux.LEAVE_VIEW_ENV: "1"}


def _tmux_attach(argv: list[str]) -> bool:
    """Whether `argv` is a `tmux attach-session` client (the one kind that can ask for the view)."""
    return "attach-session" in argv


def _attach_here(target: core.AttachTarget) -> None:
    """Attach in this terminal. Where you land depends on how you left (issue #210).

    A tmux session: Ctrl+Z and prefix+d detach to the shell, and so does Ctrl+C twice on an empty
    prompt, which is Claude quitting (the session closes). Shift+Ctrl+Z, or Ctrl+Backslash for a
    terminal that cannot report Shift, detach with a status that is the key's own (the client ccs
    runs has `tmux.LEAVE_VIEW_ENV`, and the tmux binding exits `tmux.LEAVE_VIEW_STATUS` for it) and
    land on the agents view: enter attaches the next session (resuming a stopped one) and one q or
    esc leaves to the shell. Any other way out (a lost
    connection, a crash, `ccs stop`, the session ending by itself) lands on the shell.
    A bg session: every way out lands on the shell (ccs cannot see the key; Claude's own Ctrl+Z
    detaches, and Ctrl+C twice detaches into Claude's own agents view), with a line saying that
    `ccs` opens the agents view.
    Without fzf, or with `[attach] view = false`, ccs becomes the attach command as before and the
    two tmux keys detach like Ctrl+Z. A `switch` (already inside cc's tmux) returns at once, so ccs
    runs it and is done: drawing the view would draw it in the pane just left.
    With a root `--account` the view opens on the account of the session just left.
    """
    fzf = _fzf()
    with _reporting():
        context = core.Context.load()
    if "attach-session" in target.argv or "switch-client" in target.argv:
        core.agents_server(context).set_leave_bindings()  # the same whatever the config
    if target.switch or fzf is None or not context.config.attach.view:
        _exec_in(target.argv, target.env)
        return
    while True:
        status = _run_attached(target.argv, _with_view(target))
        by_key = _tmux_attach(target.argv) and status == tmux.LEAVE_VIEW_STATUS
        if not _left_on_purpose(status) and not by_key:
            typer.echo(f"`{Path(target.argv[0]).name} attach` exited {status}", err=True)
        if not by_key:
            if not _tmux_attach(target.argv) and _left_on_purpose(status):
                typer.echo("`ccs` opens the agents view.", err=True)
            return
        shown = target.account if root_options.current().account else ""
        chosen = _agents_view(context, fzf, target, shown)
        if chosen is None:
            return
        if chosen.switch:
            _exec_in(chosen.argv, chosen.env)
            return
        target = chosen


def _agents_view(
    ctx: core.Context, fzf: str, left: core.AttachTarget, account: str
) -> core.AttachTarget | None:
    """The agents view: what to attach to next, or `None` to leave. `left` is the one just left.

    The keys that keep the picker open (stop, heal, send…) run inside it; fork, adopt and new
    start a session and attach to it, as enter does. An error is printed and the view comes back,
    so one failed action never drops you out of it.
    """
    while True:
        with _reporting():
            caller = identity.caller(ctx)
            listing = core.list_sessions(ctx, account=account, caller=caller)
        for name, status in listing.sources.items():
            if status != "ok":
                typer.echo(f"({name}) {status}", err=True)
        with _reporting():
            picked = picker.pick(
                listing,
                fzf,
                ctx.config.picker,
                ccs=_ccs_command(),
                view=left,
                scope=replace(_scope(ctx, account=account), caller=caller),
            )
        if picked is None:
            return None
        try:
            done = _act_on_pick(ctx, listing, picked)
        except CcError as error:
            typer.echo(f"error: {error}", err=True)
            continue
        if isinstance(done, core.AttachTarget):
            return done
        if done is None:
            continue
        _print_started(done)
        target = _attach_started(done)
        if target is not None:
            return target


def _attachable(row: core.Row) -> bool:
    """A live session cc runs: in the background, or in its tmux."""
    return row.session.live and row.backend in {"bg", "tmux"}


def _scope(ctx: core.Context, *, include_all: bool = False, account: str = "") -> picker.Scope:
    """What `ccs list` lists, and the accounts 1… (normal mode) choose between."""
    names = tuple(a.name for a in ctx.config.accounts.accounts) if ctx.config.accounts else ()
    return picker.Scope(include_all=include_all, account=account, accounts=names)


def _picked_row(ctx: core.Context, listing: core.Listing, picked: picker.Pick) -> core.Row:
    """The row picked: the one with its ref on its account, for another account can have that ref.

    One a reload added (stopped sessions shown, another account's, a new one) is not in
    `listing`: every session on its account is listed again, as the reload did.
    """
    row = picked.row(listing.rows)
    if row is None:
        every = core.list_sessions(ctx, include_all=True, every_age=True, account=picked.owner)
        row = picked.row(every.rows)
    if row is None:
        on = f" on {picked.owner}" if picked.owner else ""
        msg = f"no session {picked.ref}{on}"
        raise CcError(msg)
    return row


def _act_on_pick(
    ctx: core.Context, listing: core.Listing, picked: picker.Pick
) -> core.AttachTarget | core.NewResult | None:
    """Do what was picked to exactly the row's session: what to attach to, or what it started.

    The session is looked up again on its own account only, whatever the list was showing.
    """
    row = _picked_row(ctx, listing, picked)
    own = replace(ctx, only=row.session.account)
    if picked.verb == "attach" and _attachable(row):
        return core.attach_target(own, picked.ref)
    return _start_picked(own, picked, row.session)


def _start_picked(
    ctx: core.Context, picked: picker.Pick, session: core.Session
) -> core.NewResult | None:
    """The session enter (on one that is not live in the background), fork, adopt or new start.

    `None` when adopt is not confirmed. `ctx` is limited to the account of `session`, the one
    picked. A new session runs on the account the list was showing, else the root `--account`.
    """
    if picked.verb == "fork":
        return core.resume_session(ctx, picked.ref, detach=False, fork=core.NewRequest())
    if picked.verb == "new":
        if not session.cwd:
            msg = f"{session.name or session.ref} has no folder recorded"
            raise CcError(msg)
        root = root_options.current()
        request = core.NewRequest(
            dir=session.cwd,
            worktree="never" if root.no_worktree else None,
            account=picked.account or root.account or None,
        )
        return core.new_session(ctx, request)
    if picked.verb == "adopt":
        found = core.resolve_adoptable(
            str(session.pid or session.ref), ctx.read(with_subagents=False), ctx.only
        )
        typer.echo(f"adopt {session.name or session.pid}: pid {session.pid} in {found.where}")
        typer.echo("  it will be STOPPED (SIGTERM) and resumed as a background session, same id")
        if not typer.confirm("Continue?", default=False):
            return None
        return core.adopt_session(ctx, found, core.NewRequest())
    return core.resume_session(ctx, picked.ref, detach=False)


def _completing_on(ctx: typer.Context) -> str:
    """The account a TAB is limited to: the root `--account`, or the command's own after one."""
    root, own = ctx.find_root().params.get("account"), ctx.params.get("account")
    return str(own or root) if root else ""


def _complete_live(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(
        core.completion_candidates(
            core.CompletionKind.LIVE, incomplete, account=_completing_on(ctx)
        )
    )


def _complete_stopped(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(
        core.completion_candidates(
            core.CompletionKind.RESUMABLE, incomplete, account=_completing_on(ctx)
        )
    )


def _complete_adoptable(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(
        core.completion_candidates(
            core.CompletionKind.ADOPTABLE, incomplete, account=_completing_on(ctx)
        )
    )


def _complete_account(incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(core.account_candidates(incomplete, pools=False))


def _complete_target(incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(core.account_candidates(incomplete, pools=True))


def _complete_pool(incomplete: str) -> list[tuple[str, str]]:
    found = core.account_candidates(incomplete, pools=True)
    return tab.safe([c for c in found if c[1].startswith("pool")])


def _complete_keepalive(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(core.keepalive_candidates(incomplete, only=_completing_on(ctx)))


def _complete_dir(incomplete: str) -> list[tuple[str, str]]:
    return tab.safe(core.dir_candidates(incomplete))


SessionRef = Annotated[
    str, typer.Argument(help="A session's name or id.", autocompletion=_complete_live)
]
# Left out, a picker over the live (or, for resume, stopped) background sessions opens.
LiveSession = Annotated[
    str | None,
    typer.Argument(
        metavar="[SESSION]",
        help="A session's name or id; left out, pick one.",
        autocompletion=_complete_live,
        show_default=False,
    ),
]
StoppedSession = Annotated[
    str | None,
    typer.Argument(
        metavar="[SESSION]",
        help="A stopped session's name or id; left out, pick one.",
        autocompletion=_complete_stopped,
        show_default=False,
    ),
]


@app.callback()
def main(
    ctx: typer.Context,
    *,
    detach: Annotated[
        bool, typer.Option("--detach", "-d", help="With no command: `new -d` (do not attach).")
    ] = False,
    name: Annotated[
        str, typer.Option("--name", "-n", help="With no command: the new session's name.")
    ] = "",
    account: Annotated[
        str | None,
        typer.Option(
            "--account",
            autocompletion=_complete_account,
            help="Run COMMAND on this account, or only on its sessions (\\[accounts]).",
        ),
    ] = None,
    worktree: Annotated[
        str, typer.Option("--worktree", "-w", help="With no command: name its git worktree.")
    ] = "",
    no_worktree: Annotated[
        bool,
        typer.Option(
            "--no-worktree", help="With no command: run in DIR itself, not in a new worktree."
        ),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=lambda value: _print_version(value=value),
            is_eager=True,
            help="Print the version and exit.",
        ),
    ] = False,
) -> None:
    """Run, list, attach to and supervise Claude Code sessions."""
    del version
    if worktree and no_worktree:
        raise typer.BadParameter(WORKTREE_OR_NOT)
    if account is not None:
        with _reporting():
            core.check_account(account)
    options = root_options.RootOptions(
        account=account or "", worktree=worktree, no_worktree=no_worktree, name=name, detach=detach
    )
    ctx.with_resource(root_options.using(options))
    if ctx.invoked_subcommand is None:
        new(ctx, None, None)


def _split_words(
    dir_word: str | None, prompt: str | None, extra: list[str]
) -> tuple[str | None, str, tuple[str, ...]]:
    """Rebuild the `--` boundary click dropped (`ccs new -- --add-dir /x` fills DIR with a flag).

    Everything from the first dash-word on is raw claude arguments, IN ORDER, so a flag keeps its
    value (`--add-dir /x` stays together). A prompt that itself starts with `-` is not supported.
    """
    words = [w for w in (dir_word, prompt) if w is not None] + list(extra)
    first_dash = next((i for i, w in enumerate(words) if w.startswith("-")), len(words))
    positional, raw = words[:first_dash], words[first_dash:]
    return (
        positional[0] if positional else None,
        positional[1] if len(positional) > 1 else "",
        tuple(raw),
    )


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def new(
    ctx: typer.Context,
    dir_word: Annotated[
        str | None,
        typer.Argument(
            metavar="[DIR]",
            help="A path, a name under \\[new] code_dir, owner/repo or a git URL.",
            autocompletion=_complete_dir,
        ),
    ] = None,
    prompt: Annotated[str | None, typer.Argument(metavar="[PROMPT]", help="First message.")] = None,
    *,
    name: Annotated[
        str, typer.Option("--name", "-n", help="Session name (default <dir>-<HHMM>).")
    ] = "",
    detach: Annotated[
        bool, typer.Option("--detach", "-d", help="Start it and do not attach.")
    ] = False,
    create_dir: Annotated[
        bool, typer.Option("--create-dir", help="Create DIR if missing.")
    ] = False,
    worktree: Annotated[
        str, typer.Option("--worktree", "-w", help="Name the session's git worktree.")
    ] = "",
    no_worktree: Annotated[
        bool,
        typer.Option("--no-worktree", help="Run in DIR itself, not in a new git worktree."),
    ] = False,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    agent: Annotated[str | None, typer.Option("--agent")] = None,
    effort: Annotated[str | None, typer.Option("--effort")] = None,
    perm: Annotated[
        str | None, typer.Option("--perm", help="claude --permission-mode (or danger / settings).")
    ] = None,
    danger: Annotated[
        bool, typer.Option("--danger", help="--dangerously-skip-permissions.")
    ] = False,
    trust: Annotated[
        bool, typer.Option("--trust/--no-trust", help="Pre-accept workspace trust for DIR.")
    ] = True,
    account: Annotated[
        str | None,
        typer.Option(
            "--account",
            autocompletion=_complete_account,
            help="Run on this account (\\[accounts]).",
        ),
    ] = None,
    pool: Annotated[
        str | None,
        typer.Option(
            "--pool", autocompletion=_complete_pool, help="Run on this pool's first usable account."
        ),
    ] = None,
    explain: Annotated[
        bool,
        typer.Option("--explain", help="Say which account it would use and why; start nothing."),
    ] = False,
    force_settings: Annotated[
        bool,
        typer.Option(
            "--force-settings", help="Launch with --settings/--setting-sources anyway (accounts)."
        ),
    ] = False,
    tmux: Annotated[
        bool, typer.Option("--tmux", help="Run it in cc's tmux server (`\\[new] backend`).")
    ] = False,
    bg: Annotated[
        bool, typer.Option("--bg", help="Run it in Claude Code's background daemon.")
    ] = False,
) -> None:
    r"""Start a session with Remote Control on, then attach to it.

    Where it runs is `\[new] backend` (tmux, the default: cc's own tmux server; bg: Claude Code's
    background daemon), or `--tmux`/`--bg` for this one.

    Raw `claude` arguments go after `--`; the ones cc sets itself are refused.

    Exit 4 (`START UNKNOWN`) means claude printed an id but ccs cannot confirm the session: do not
    start it again.
    """
    root = root_options.current()
    detach = detach or root.detach
    name = name or root.name
    if not account and not pool:
        account = root.account or account
    if perm and danger:
        msg = "--perm and --danger cannot be combined; pass one"
        raise typer.BadParameter(msg)
    if tmux and bg:
        msg = "--tmux and --bg cannot be combined; pass one"
        raise typer.BadParameter(msg)
    backend = "tmux" if tmux else ("bg" if bg else None)
    if worktree and no_worktree:
        raise typer.BadParameter(WORKTREE_OR_NOT)
    if not worktree and not no_worktree:  # either one here wins over both before the command
        worktree, no_worktree = root.worktree, root.no_worktree
    if worktree in {"auto", "never"}:
        msg = f"-w {worktree}: `auto` and `never` are reserved; name the worktree something else"
        raise typer.BadParameter(msg)
    # None: `[new] worktree` decides (issue #30).
    tree: str | None = "never" if no_worktree else worktree or None
    dir_word, prompt_text, extra = _split_words(dir_word, prompt, ctx.args)
    if explain:
        request = core.NewRequest(
            dir=dir_word,
            name=name,
            detach=detach,
            worktree=tree,
            account=account,
            pool=pool,
            extra=extra,
            force_settings=force_settings,
        )
        with _reporting():
            lines = core.explain_new(core.Context.load(), request)
        typer.echo("\n".join(lines))
        return
    if not detach and not _has_tty():
        msg = "attaching needs a terminal; pass -d/--detach to start the session without attaching"
        raise typer.BadParameter(msg)
    request = core.NewRequest(
        dir=dir_word,
        prompt=prompt_text,
        name=name,
        detach=detach,
        create_dir=create_dir,
        permission="danger" if danger else perm,
        model=model,
        agent=agent,
        effort=effort,
        worktree=tree,
        trust=trust,
        extra=extra,
        account=account,
        pool=pool,
        force_settings=force_settings,
        backend=backend,
    )
    with _reporting():
        result = core.new_session(core.Context.load(), request)
    _report_started(result)


def _report_started(result: core.NewResult) -> None:
    """What `new`, `resume` and `adopt` print, then the attach unless detached."""
    _print_started(result)
    target = _attach_started(result)
    if target is not None:
        _attach_here(target)


def _attach_started(result: core.NewResult) -> core.AttachTarget | None:
    """How to attach to the session just started; `None` when it was started detached."""
    if not result.attach:
        return None
    return core.AttachTarget(
        result.attach,
        result.attach_env,
        result.session.ref,
        switch=result.attach_switch,
        account=result.account,
    )


def _shown_id(session: core.Session) -> str:
    """A bg session's short id; a tmux session's conversation id (it has no short id)."""
    return session.id or session.session_id


def _print_started(result: core.NewResult) -> None:
    """What `new`, `resume` and `adopt` print about the session they started."""
    for note in result.notes:
        typer.echo(note)
    on = f" on {result.account}" if result.account else ""
    typer.echo(
        f"{result.outcome}: {result.session.name} ({_shown_id(result.session)}){on} "
        f"in {result.work_dir}"
    )
    typer.echo(f"  phone:  {result.link or 'not seen yet; `ccs list` shows RC once it connects'}")
    typer.echo(f"  attach: ccs attach {result.session.name or _shown_id(result.session)}")
    # By id: it outlives a rename, and stopped sessions can share a name.
    typer.echo(f"  resume: ccs resume {result.session.session_id or result.session.id}")
    typer.echo(f"  debug:  {result.debug_log}")


def _resume(
    session: StoppedSession = None,
    *,
    detach: Annotated[bool, typer.Option("--detach", "-d", help="Do not attach.")] = False,
    fork: Annotated[
        bool, typer.Option("--fork", help="Start a COPY with new options (a new id).")
    ] = False,
    name: Annotated[str, typer.Option("--name", "-n", help="With --fork: the copy's name.")] = "",
    perm: Annotated[
        str | None, typer.Option("--perm", help="With --fork: permission mode.")
    ] = None,
    trust: Annotated[
        bool,
        typer.Option(
            "--trust",
            help="Approve the session's folder in trusted-dirs and pre-accept workspace trust.",
        ),
    ] = False,
    account: Annotated[
        str | None,
        typer.Option(
            "--account",
            autocompletion=_complete_account,
            help="Must be the session's own account (it never moves).",
        ),
    ] = None,
    tmux: Annotated[
        bool, typer.Option("--tmux", help="Resume it in cc's tmux, and from now on.")
    ] = False,
    bg: Annotated[
        bool, typer.Option("--bg", help="Resume it in the background, from now on.")
    ] = False,
) -> None:
    """Bring a stopped session back under the same id, then attach.

    A bare resume reuses the options claude saved; `--fork` passes new ones, which makes a copy.
    The folder must be trusted or listed in trusted-dirs; `--trust` approves it. Exit 4
    (`START UNKNOWN`) means ccs cannot confirm it started: do not start it again yet.
    """
    if not detach and not _has_tty():
        msg = "attaching needs a terminal; pass -d/--detach"
        raise typer.BadParameter(msg)
    if tmux and bg:
        msg = "--tmux and --bg cannot be combined; pass one"
        raise typer.BadParameter(msg)
    backend = "tmux" if tmux else ("bg" if bg else None)
    context, session = _pick_session(session, "resume it", stopped=True, account=account)
    request = core.NewRequest(name=name, detach=detach, permission=perm) if fork else None
    with _reporting():
        # `account` only when given, so the call is 0.1's exactly without accounts.
        result = core.resume_session(
            context,
            session,
            detach=detach,
            fork=request,
            trust=trust,
            account=account or None,
            backend=backend,
        )
    _report_started(result)


def _move(
    session: LiveSession = None,
    *,
    to: Annotated[str, typer.Option("--to", help="tmux or bg.")] = "",
    force: Annotated[bool, typer.Option("--force", help="Even mid-turn or attached.")] = False,
) -> None:
    """Run a session on the other backend (tmux or bg): the same conversation, name and account.

    It is stopped where it runs and resumed on the other; Remote Control comes back.
    """
    if to not in {"tmux", "bg"}:
        msg = "--to must be tmux or bg"
        raise typer.BadParameter(msg)
    context, session = _pick_session(session, f"move it to {to}")
    with _reporting():
        result = core.move_session(context, session, to, force=force)
    _print_started(result)


def _move_to(to: str) -> None:
    def command(
        session: LiveSession = None,
        *,
        force: Annotated[bool, typer.Option("--force", help="Even mid-turn or attached.")] = False,
    ) -> None:
        _move(session, to=to, force=force)

    command.__doc__ = f"Move a session to {to} (`ccs move SESSION --to {to}`)."
    app.command(to)(command)


app.command("move")(_move)
_move_to("tmux")
_move_to("bg")
app.command("resume")(_resume)
app.command("r", hidden=True)(_resume)


@app.command()
def restore(
    refs: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[SESSION]...", help="Lost sessions, by name or id.", show_default=False
        ),
    ] = None,
    *,
    everything: Annotated[
        bool, typer.Option("--all", help="Every lost session except crew workers.")
    ] = False,
    crew: Annotated[bool, typer.Option("--crew", help="With --all: crew workers too.")] = False,
    forget: Annotated[
        bool, typer.Option("--forget", help="Stop offering them; nothing is started or deleted.")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="List them as JSON and exit.")] = False,
) -> None:
    """Bring back the sessions a restart or a crash took.

    Lists what was running when the Mac, cc's tmux server or Claude's background daemon went down,
    and asks which to resume. Each comes back under the same id, account, backend and folder, and
    sits idle: nothing is sent to it. Sessions you closed or stopped are not listed. Exit 1 when
    any could not be resumed.
    """
    refusals = {
        "name sessions or pass --all, not both": refs and everything,
        "--crew goes with --all": crew and not everything,
        "--json only lists; it takes no session and no other option": as_json
        and (refs or everything or forget),
    }
    for msg, refused in refusals.items():
        if refused:
            raise typer.BadParameter(msg)
    with _reporting():
        context = _load()
        found, unreadable = core.read_sessions_tolerant(context, include_all=True)
        book = recovery.look(context, found, unreadable=unreadable)
        shown = recovery.items(context, book)
    if as_json:
        typer.echo(json.dumps([item.as_dict() for item in shown], indent=2))
        return
    with _reporting():
        recovery.told(context, [item.seen.uuid for item in shown])  # no notification after this
    for name, why in unreadable.items():
        typer.echo(f"({name or 'claude'}) {why}", err=True)
    if not shown and not refs:
        typer.echo("no lost sessions")
        return
    with _reporting():
        if refs:
            chosen = recovery.find(context, book, refs, shown)
        elif everything:
            chosen = [item for item in shown if crew or not item.child]
            if not chosen:
                typer.echo(f"only crew workers were lost ({len(shown)}); add --crew for those")
        else:
            chosen = shown if forget else _ask_which(shown)
        if forget:
            recovery.forget(context, [item.seen.uuid for item in chosen])
            typer.echo(f"forgot {len(chosen)}; `ccs resume` still reaches them")
            return
    _restore(context, chosen)


def _ask_which(shown: list[recovery.Item]) -> list[recovery.Item]:
    """The lost sessions picked at the prompt; without a terminal they are only listed."""
    typer.echo(recovery.format_items(shown, time.time()))
    if not _has_tty():
        typer.echo("`ccs restore SESSION...` or `ccs restore --all` resumes them", err=True)
        return []
    question = "Restore which? (enter: all but crew workers; 1,3-5; all; none)"
    return recovery.choose(typer.prompt(question, default="", show_default=False), shown)


def _restore(ctx: core.Context, chosen: list[recovery.Item]) -> None:
    def report(result: recovery.Result) -> None:
        line = f"{result.item.seen.name or result.item.seen.uuid}: {result.text}"
        typer.echo(line if result.ok else f"{line}; next: `{result.next_step}`", err=not result.ok)

    with _reporting():
        results = recovery.restore(ctx, chosen, report)
        for item in recovery.asking(ctx, results):
            who = item.seen.name or item.seen.uuid
            typer.echo(f"{who}: Claude is asking how to resume; `ccs attach {item.seen.uuid}`")
    failed = sum(1 for result in results if not result.ok)
    if results:
        typer.echo(f"{len(results) - failed} of {len(results)} running")
    if failed:
        raise typer.Exit(EXIT_ERROR)


@app.command()
def adopt(
    ctx: typer.Context,
    target: Annotated[
        str | None,
        typer.Argument(
            metavar="[NAME|PID]", help="An interactive session.", autocompletion=_complete_adoptable
        ),
    ] = None,
    *,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Even mid-turn (busy).")] = False,
    detach: Annotated[bool, typer.Option("--detach", "-d", help="Do not attach after.")] = False,
    name: Annotated[str, typer.Option("--name", "-n", help="The background session's name.")] = "",
    all_legacy: Annotated[
        bool, typer.Option("--all-legacy", help="Every session left in a legacy tmux pane.")
    ] = False,
    manifest: Annotated[
        Path | None, typer.Option("--manifest", help="Where the drain records its plan/results.")
    ] = None,
    retry: Annotated[
        bool, typer.Option("--retry", help="With --manifest: take the entries still pending.")
    ] = False,
    trust: Annotated[
        bool,
        typer.Option(
            "--trust",
            help="Approve the session's folder in trusted-dirs and pre-accept workspace trust.",
        ),
    ] = False,
) -> None:
    """Move a session running outside cc into a background session (it is stopped and resumed).

    The session's process is sent SIGTERM (then SIGKILL after 10 s) and `claude --bg --resume` is
    run in its directory with Remote Control on. Only that one process is touched; a tmux pane,
    its shell and its session are left alone. A folder that is not trusted or listed in
    trusted-dirs is refused before anything is stopped; `--trust` approves it (the drain records
    such a session as pending, for `--retry`).
    """
    del ctx
    if all_legacy or retry:
        if manifest is None:
            msg = "--all-legacy and --retry need --manifest FILE"
            raise typer.BadParameter(msg)
        with _reporting():
            entries = core.drain_legacy(_load(), manifest, retry=retry, force=force, trust=trust)
        for entry in entries:
            typer.echo(f"{entry.get('name') or entry.get('pid')}: {entry.get('result')}")
        typer.echo(f"manifest: {manifest}")
        return
    if target is None:
        msg = "name a session (NAME or PID), or pass --all-legacy --manifest FILE"
        raise typer.BadParameter(msg)
    if not detach and not _has_tty():
        msg = "attaching needs a terminal; pass -d/--detach"
        raise typer.BadParameter(msg)
    context = _load()
    with _reporting():
        found = core.resolve_adoptable(target, context.read(), context.only)
    s = found.session
    typer.echo(
        f"adopt {s.name or s.pid}: pid {s.pid} in {found.where}, {s.state.value}, cwd {s.cwd}"
    )
    typer.echo("  it will be STOPPED (SIGTERM) and resumed as a background session, same id")
    if not yes and not typer.confirm("Continue?", default=False):
        raise typer.Exit(EXIT_ERROR)
    request = core.NewRequest(name=name, detach=detach)
    with _reporting():
        result = core.adopt_session(context, found, request, force=force, trust=trust)
    _report_started(result)


@app.command()
def doctor() -> None:
    """Versions, the daemon, every source's status, keepalive pins, shadowing, legacy sessions."""
    with _reporting():
        report = core.doctor(core.Context.load())
    for line in report.lines:
        marker = "!! " if line in report.problems else "   "
        typer.echo(f"{marker}{line}")
    if report.problems:
        typer.echo(f"{len(report.problems)} problem(s)")
        raise typer.Exit(EXIT_PROBLEMS)
    typer.echo("ok")


def _resume_to_attach(
    ctx: core.Context, stopped: core.Session, *, nest: bool
) -> core.AttachTarget | None:
    """Offer to resume the stopped session `attach` was given; what to attach to if it was.

    `None` when it runs but cannot be attached to from here (the receipt's notes say why).
    """
    uuid = stopped.session_id
    who = f"{stopped.name} ({uuid})" if stopped.name else uuid
    if not typer.confirm(f"{who} is {stopped.state.value}. Resume it?", default=True):
        typer.echo(f"not resumed; `ccs resume {uuid}` brings it back", err=True)
        raise typer.Exit(EXIT_ERROR)
    with _reporting():
        result = core.resume_session(ctx, uuid, detach=nest)
    _print_started(result)
    if not nest:
        return _attach_started(result)
    with _reporting():
        return core.attach_target(ctx, uuid, nest=True)


def _attach(
    session: LiveSession = None,
    *,
    nest: Annotated[
        bool, typer.Option("--nest", help="Attach a tmux session from inside another tmux.")
    ] = False,
) -> None:
    r"""Open the session in this terminal (`claude attach`, or tmux).

    A tmux session: Ctrl+Z or prefix+d leaves it running and lands on the shell; Shift+Ctrl+Z, or
    Ctrl+Backslash where the terminal cannot report Shift, does the same and opens the agents view.
    Ctrl+C twice on an empty prompt closes it (Claude quits; one Ctrl+C clears typed text or
    interrupts a reply) and lands on the shell. Shift+Ctrl+C is not bound.

    A background session (`claude attach`): every way out keeps it running and lands on the shell,
    and `ccs` opens the agents view. Ctrl+Z, Left on an empty prompt and /exit detach; Ctrl+C
    twice on an empty prompt detaches into Claude's own agents view (it never closes a background
    session: `/stop` or `ccs stop` does). Shift+Ctrl+Z and Ctrl+Backslash do nothing special.

    A lost connection or a session that ends by itself lands on the shell. With
    `\[attach] view = false` (or no fzf) the view never opens and the Shift keys detach like
    Ctrl+Z. ccs binds those two keys only if you have not (a key you bound is left alone); a
    read-only client (`attach -r`) cannot use them: prefix+d leaves there.

    A stopped session: asks whether to resume it, then attaches.
    """
    if not _has_tty():
        msg = "attach needs a terminal (`ccs peek` shows the screen without one)"
        raise typer.BadParameter(msg)
    context, session = _pick_session(session, "attach")
    target: core.AttachTarget | core.Session | None
    with _reporting():
        try:
            target = core.attach_target(context, session, nest=nest)
        except SourceUnreadableError:
            raise
        except CcError:
            target = core.stopped_instead(context, session)
            if target is None:
                raise
    if isinstance(target, core.Session):
        target = _resume_to_attach(context, target, nest=nest)
    if target is not None:
        _attach_here(target)


app.command("attach")(_attach)
app.command("a", hidden=True)(_attach)


@app.command()
def stop(
    session: LiveSession = None,
    *,
    force: Annotated[
        bool, typer.Option("--force", help="A keepalive session too: pauses its supervision first.")
    ] = False,
    no_cascade: Annotated[
        bool, typer.Option("--no-cascade", help="Stop only this session.")
    ] = False,
) -> None:
    """Stop a background session (`claude stop <id>`); its conversation is kept."""
    context, session = _pick_session(session, "stop it")
    result = core.StopResult(cascade=not no_cascade)
    stopped = None
    failure = None
    try:
        stopped = core.stop_session(context, session, force=force, result=result)
    except CcError as error:
        failure = error
    for uuid in result.stopped[:-1] if stopped else result.stopped:
        typer.echo(f"stopped {uuid}")
    if stopped:
        typer.echo(f"stopped {stopped.name} ({_shown_id(stopped)})")
    for uuid in result.skipped_independent:
        typer.echo(f"skipped {uuid}: independent")
    for item in result.skipped + result.failed:
        typer.echo(f"{item['session']}: {item['reason']}")
    if result.failed:
        if failure:
            typer.echo(f"error: {failure}", err=True)
        raise typer.Exit(3)
    if failure:
        with _reporting():
            raise failure


@app.command()
def heal(
    session: LiveSession = None,
    *,
    force: Annotated[
        bool,
        typer.Option("--force", help="Even when ps cannot tell whether a terminal is attached."),
    ] = False,
) -> None:
    """Reconnect Remote Control: respawn when idle and unattached, else type /remote-control.

    Reports healed only on a fresh heartbeat; otherwise "cannot verify" and exit 3.
    """
    context, session = _pick_session(session, "heal it")
    with _reporting():
        result = core.heal_session(context, session, force=force)
    typer.echo(
        f"healed {result.session.name} ({result.session.id}): {result.step}, {result.evidence}"
    )


@app.command()
def restart(
    session: LiveSession = None,
    *,
    force: Annotated[bool, typer.Option("--force", help="Even mid-turn or attached.")] = False,
    fresh: Annotated[
        bool,
        typer.Option("--fresh", help="Stop, then a NEW session with the same name and options."),
    ] = False,
) -> None:
    """`claude respawn <id>`: same conversation, current binary, Remote Control reconnects.

    A keepalive session also gets its entry's permission mode and agent when its saved ones differ.
    """
    context, session = _pick_session(session, "restart it")
    with _reporting():
        result = core.restart_session(context, session, force=force, fresh=fresh)
    if isinstance(result, core.NewResult):
        _report_started(result)
    else:
        typer.echo(f"respawned {result.name} ({result.id})")


@app.command()
def keep(
    entry: Annotated[
        str,
        typer.Argument(
            metavar="NAME", help="A keepalive key or name.", autocompletion=_complete_keepalive
        ),
    ],
    state: Annotated[str | None, typer.Argument(metavar="[on|off]")] = None,
) -> None:
    """Show or change whether `ccs supervise` keeps a keepalive entry alive."""
    if state not in {None, "on", "off"}:
        msg = "state must be `on` or `off`"
        raise typer.BadParameter(msg)
    with _reporting():
        status = core.keep(_load(), entry, on=None if state is None else state == "on")
    bound = status.bound_to or "unbound"
    mode = "supervised" if status.supervised else "paused"
    typer.echo(f"{status.key} ({status.name or 'unnamed'}): {mode}, {bound}")


@app.command(hidden=True)
def supervise(
    *,
    once: Annotated[bool, typer.Option("--once", help="One tick, then exit.")] = False,
) -> None:
    """The supervisor loop (run by launchd): keeps every keepalive entry alive and reachable."""
    with _reporting():
        context = core.Context.load()
    from agent_sessions import supervise as loop

    raise typer.Exit(loop.run(context, once=once, tick=float(context.config.supervise.tick)))


def _fzf() -> str | None:
    return shutil.which("fzf")


def _ccs_command() -> str:
    """The shell command for this very ccs (its interpreter), never another `ccs` on PATH.

    `-P` keeps the current directory off `sys.path`: fzf runs the preview wherever ccs was
    started, and a repo there must not be able to plant a module the preview imports.
    """
    return shlex.join([sys.executable, "-P", "-m", "agent_sessions"])


def picker_lines(listing: core.Listing, config_dirs: dict[str, str] | None = None) -> list[str]:
    """0.2's name for the picker's fzf lines (no header); `agent_sessions.picker.lines` now."""
    del config_dirs  # the preview resolves the account itself now
    return picker.lines(listing)[1:]


def run_picker(
    listing: core.Listing,
    fzf: str,
    claude_exe: str,
    config_dirs: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """0.2's picker call, (key, ref) or None; `agent_sessions.picker.run` now."""
    del claude_exe, config_dirs  # the preview is `ccs _preview` now
    picked = picker.run(listing, fzf, PickerConfig(), ccs=_ccs_command())
    return None if picked is None else (picked.key, picked.ref)


def _picked(
    ctx: core.Context, listing: core.Listing, fzf: str, scope: picker.Scope, caller: identity.Caller
) -> None:
    with _reporting():
        picked = picker.pick(
            listing, fzf, ctx.config.picker, ccs=_ccs_command(), scope=replace(scope, caller=caller)
        )
    if picked is None:
        return
    with _reporting():
        done = _act_on_pick(ctx, listing, picked)
    if isinstance(done, core.AttachTarget):
        _attach_here(done)
    elif done is not None:
        _report_started(done)


def _pick_session(
    session: str | None, action: str, *, stopped: bool = False, account: str | None = None
) -> tuple[core.Context, str]:
    """`session`, or (left out) one picked from the live (`stopped`: resumable) sessions.

    With it, the Context to look it up in: `_load`'s, or a picked one's account only, for another
    account can have a session with the same short id.

    Picking needs a terminal and fzf; without them a missing session is a usage error. `action`
    is what enter does, for the picker's header. Every stopped session is offered, however old.
    With a root `--account` only that account's are (or `account`'s, the command's own).
    """
    if session:
        with _reporting():
            return _load(account), session
    fzf = _fzf()
    if fzf is None or not _has_tty():
        msg = "name a session (on a terminal with fzf installed, leaving it out opens a picker)"
        raise typer.BadParameter(msg, param_hint="SESSION")
    with _reporting():
        context = _load(account)
        scope = picker.Scope(
            pick="stopped" if stopped else "live", action=action, account=context.only
        )
        caller = identity.caller(context)
        listing = picker.relist(context, scope, caller)
    for name, status in listing.sources.items():
        if status != "ok":  # what could not be read may hold the session wanted
            typer.echo(f"({name}) {status}", err=True)
    if not listing.rows:
        on = f" on {context.only}" if context.only else ""
        typer.echo(f"no {'stopped' if stopped else 'live'} session to pick{on}", err=True)
        raise typer.Exit(EXIT_ERROR)
    with _reporting():
        picked = picker.pick(
            listing,
            fzf,
            context.config.picker,
            ccs=_ccs_command(),
            scope=replace(scope, caller=caller),
        )
    if picked is None:
        raise typer.Exit(EXIT_ERROR)
    return replace(context, only=picked.owner or context.only), picked.ref


def _to_fzf(text: str) -> None:
    """Write `text` for fzf (`--ansi`): its colours kept, though stdout is a pipe, not a tty."""
    typer.echo(text, color=True)


@app.command("_preview", hidden=True)
def preview_command(
    ref: Annotated[str, typer.Argument()],
    card: Annotated[str, typer.Argument()] = "",
    shows: Annotated[str, typer.Argument()] = picker.SCREEN,
    account: Annotated[str, typer.Argument()] = "",
    *,
    rows: Annotated[int, typer.Option(envvar="FZF_PREVIEW_LINES")] = 40,
    columns: Annotated[int, typer.Option(envvar="FZF_PREVIEW_COLUMNS")] = 80,
    state: Annotated[Path | None, typer.Option("--state")] = None,
) -> None:
    """The picker's preview pane (fzf runs it): the keys, a screen, a conversation or a card."""
    colours: dict[str, str] = {}
    if state is not None:
        scope = picker.Scope.load(state)
        if scope.help:
            typer.echo("\n".join(scope.help_lines))
            return
        colours = dict(scope.account_sgr)
    conversation = shows.startswith(picker.CONVERSATION + picker.CARD_SEP)
    if shows != picker.SCREEN and not conversation:  # no screen, no transcript: the card
        _to_fzf("\n".join(picker.card_preview(card, ref, columns, colours)))
        return
    try:
        context = replace(core.Context.load(), only=account)
    except CcError:
        _to_fzf("\n".join(picker.card_preview(card, ref, columns, colours)))
        return
    if conversation:  # no need to ask claude: the transcript is on disk
        shown = picker.conversation_preview(context, card, shows, rows, columns, colours)
    else:
        shown = picker.preview(context, ref, card, rows, columns, colours)
    _to_fzf("\n".join(shown))


@app.command(
    "_exec",
    hidden=True,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def exec_command(
    ctx: typer.Context,
    account: Annotated[str, typer.Option("--account", help="Run claude as this account.")] = "",
    env_file: Annotated[
        Path | None, typer.Option("--env-file", help="The launch's environment (read once).")
    ] = None,
    cwd: Annotated[Path | None, typer.Option("--cwd", help="Start claude in this folder.")] = None,
) -> None:
    """Inside an agents tmux pane: rebuild the environment, then become claude (issue #13 §3).

    The tmux server's own environment (another account's CLAUDE_CONFIG_DIR, the Claude session it
    was started from) never reaches claude: the same filter as every other launch, and with
    `--account` that account's variables. `--cwd` moves into the launch's folder first, whatever
    folder tmux started the pane in.
    """
    argv = list(ctx.args)
    if not argv:
        msg = "nothing to run: `ccs _exec [--account NAME] -- CLAUDE ARGS…`"
        raise typer.BadParameter(msg)
    with _reporting():
        env = (
            core.read_launch_env(env_file, core.clean_env())
            if env_file is not None
            else core.exec_environment(account or None)
        )
        if cwd is not None:
            core.enter_launch_dir(cwd, env)
    _execve(argv, env)


@app.command("_key", hidden=True)
def key_command(
    verb: Annotated[str, typer.Argument()],
    ref: Annotated[str, typer.Argument()] = "",
    account: Annotated[str, typer.Argument()] = "",
) -> None:
    """A picker key that keeps it open (fzf runs it): VERB on ACCOUNT's session REF, on the tty."""
    if verb not in picker_keys.VERBS:
        msg = f"not a picker verb: {verb} (known: {', '.join(picker_keys.VERBS)})"
        raise typer.BadParameter(msg)
    try:
        with picker_keys.open_terminal() as terminal:
            picker_keys.run(verb, ref, terminal, core.Context.load, account=account)
    except OSError as error:  # no terminal to talk on: fzf shows nothing either way
        typer.echo(f"error: no terminal: {error}", err=True)
        raise typer.Exit(EXIT_ERROR) from error


@app.command("_lines", hidden=True)
def lines_command(
    state: Annotated[Path, typer.Argument()],
    *,
    toggle_all: Annotated[bool, typer.Option("--all")] = False,
    account: Annotated[int | None, typer.Option("--account")] = None,
) -> None:
    """The picker's list again (fzf reloads it): `a` and 1… change what it holds first."""
    scope = picker.rescope(state, toggle_all=toggle_all, account=account)
    try:
        ctx = core.Context.load()
        listing = picker.relist(ctx, scope, identity.caller(ctx))
    except CcError as error:
        typer.echo(f"error: {error}\t\t\t")  # in the header line's place, where fzf shows it
        return
    settings = ctx.config.picker
    width = picker.list_width(settings, picker.terminal_columns())
    colours = settings.account_sgr()
    _to_fzf("\n".join(picker.lines(listing, action=scope.action, width=width, colours=colours)))


@app.command("_help", hidden=True)
def help_command(state: Annotated[Path, typer.Argument()]) -> None:
    """The picker's help key (fzf runs it): the preview shows the keys, or the session again."""
    picker.toggle_help(state)


def _list(
    *,
    plain: Annotated[bool, typer.Option("--plain", help="A table, never the picker.")] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="JSON: sessions and source statuses.")
    ] = False,
    include_all: Annotated[bool, typer.Option("--all", help="Include stopped sessions.")] = False,
    account: Annotated[
        str,
        typer.Option(
            "--account",
            autocompletion=_complete_account,
            help="Only this account's sessions (\\[accounts]).",
        ),
    ] = "",
) -> None:
    """Every session `claude agents --json` knows, with cc's normalised STATE and RC.

    On a terminal with fzf installed this is a picker: enter attaches, ? lists its keys.
    """
    account = account or root_options.current().account
    with _reporting():
        context = core.Context.load()  # not limited: the picker's 1, 2… show other accounts
        reads = registry.Reading(
            include_all=include_all
        )  # this command's one reading of `claude agents`
        caller = identity.caller(context, reads)
        listing = core.list_sessions(
            context, include_all=include_all, account=account, caller=caller, reads=reads
        )
        busy = heavy.dashboard_line(context.paths.home)
        if busy:
            listing = replace(listing, notices=(*listing.notices, busy))
    fzf = _fzf()
    if as_json:
        typer.echo(json.dumps(listing.as_dict(), indent=2))
    elif not plain and fzf and _has_tty() and listing.rows:
        for name, status in listing.sources.items():
            if status != "ok":
                typer.echo(f"({name}) {status}")
        for notice in listing.notices:
            typer.echo(notice)
        _picked(
            context, listing, fzf, _scope(context, include_all=include_all, account=account), caller
        )
        return
    else:
        colours = context.config.picker.account_sgr() if _colour_out() else None
        typer.echo(core.format_plain(listing, colours=colours))
    if any(status != "ok" for status in listing.sources.values()):
        raise typer.Exit(EXIT_UNREADABLE)


app.command("list")(_list)
app.command("ls", hidden=True)(_list)


@app.command(
    name="claude",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def claude_passthrough(ctx: typer.Context) -> None:
    r"""Run `claude ARGS…` unchanged (exec).

    With `\[accounts]`, a leading `--account NAME` or `--pool NAME` picks the account (else the one
    before `claude`, else the same rules as `new`, for this folder), and the identity check runs
    first.
    """
    with _reporting():
        context = core.Context.load()
        if not context.multi:
            argv = context.claude.passthrough_argv(tuple(ctx.args))
            _exec_in(argv, context.exec_env(None))
            return
        argv, env, notes = core.passthrough_command(
            context, list(ctx.args), Path.cwd(), account=root_options.current().account or None
        )
        for note in notes:  # stderr, so what claude prints on stdout is unchanged
            typer.echo(note, err=True)
    _execve(argv, env)


@app.command(name="peek")
def peek_command(
    session: LiveSession = None,
    *,
    lines: Annotated[int, typer.Option("-n", "--lines", help="Rows from the bottom.")] = 40,
    raw: Annotated[
        bool, typer.Option("--raw", help="What was read: `claude logs`, or the tmux pane.")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Rows plus the parsed view.")] = False,
    color: Annotated[
        bool | None,
        typer.Option(
            "--color/--no-color",
            help="The screen's own colours (default: on a terminal, unless NO_COLOR is set).",
            show_default=False,
        ),
    ] = None,
) -> None:
    """The session's screen without attaching: `claude logs`, rendered."""
    ctx, session = _pick_session(session, "show its screen")
    with _reporting():
        result = core.peek(ctx, session, lines=lines)
        read = (
            core.session_row(ctx, result.session, identity.caller(ctx))
            if as_json and not raw
            else None
        )
    if raw:
        sys.stdout.write(result.raw)
    elif read is not None:
        typer.echo(json.dumps(result.result(*read), indent=2))
    elif _colour_wanted(flag=color) and result.rendered is not None:
        styled = result.rendered.styled_rows()
        styled = styled[len(styled) - len(result.rows) :]  # the same rows as without colour
        # color=True: click strips escapes from output that is not a terminal, even when asked.
        typer.echo("\n".join(ansi(row) for row in styled), color=True)
    else:
        typer.echo("\n".join(result.rows))


def _colour_wanted(*, flag: bool | None) -> bool:
    """`--color`/`--no-color` as given, else colour on a terminal unless NO_COLOR is set."""
    if flag is not None:
        return flag
    return _stdout_is_tty() and not core.clean_env().get("NO_COLOR")


def _stdout_is_tty() -> bool:
    return sys.stdout.isatty()


@app.command()
def send(
    session: LiveSession = None,
    message: Annotated[
        str | None, typer.Argument(metavar="[MSG]", help="The text; stdin when omitted.")
    ] = None,
    *,
    wait_idle: Annotated[
        float | None,
        typer.Option("--wait-idle", help="Wait up to SECS (max 600) for idle before sending."),
    ] = None,
    label: Annotated[str, typer.Option("--as", help="Prefix the text with [LABEL].")] = "",
    no_enter: Annotated[bool, typer.Option("--no-enter", help="Type it, do not submit.")] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Also a keepalive session, or one with a terminal attached."),
    ] = False,
    while_attached: Annotated[
        bool | None,
        typer.Option(
            "--while-attached/--no-while-attached",
            help="Also when a terminal is attached: puts its draft aside, then back "
            "(default: `\\[send] while_attached`, off).",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Deliver a message: attach privately, type it into an EMPTY input box, confirm, detach.

    Idle and busy sessions take it (claude queues mid-turn input); waiting, shell-mode, stopped
    and unknown ones are refused with the reason. Exit 3 means typed but not confirmed.
    """
    context, session = _pick_session(session, "send it the message")
    if message is None and _has_tty():  # nothing piped in: ask rather than wait silently
        message = typer.prompt("message")
    text = message if message is not None else sys.stdin.read()
    if not text.strip():
        msg = "nothing to send (pass MSG or pipe it in)"
        raise typer.BadParameter(msg)
    request = core.SendRequest(
        text=text.rstrip("\n"),
        enter=not no_enter,
        force=force,
        wait_idle=wait_idle,
        label=label,
        while_attached=while_attached,
    )
    with _reporting():
        result = core.send_message(context, session, request)
    shown = _shown_id(result.session)
    typer.echo(f"delivered to {result.session.name} ({shown}): {result.confirmed_by}")
    if result.notice:
        typer.echo(f"note: {result.notice}", err=True)


@app.command()
def rename(session: SessionRef, new_name: Annotated[str, typer.Argument(metavar="NEW")]) -> None:
    """Rename a session by typing `/rename NEW` through the send gate (never a keepalive one)."""
    with _reporting():
        result = core.rename_session(_load(), session, new_name)
    typer.echo(
        f"renamed {result.session.name} ({result.session.id}) -> {new_name}: {result.confirmed_by}"
    )


mcp_app = typer.Typer(
    name="mcp",
    help="Serve the same operations as MCP tools over stdio; `install` registers it with claude.",
    invoke_without_command=True,
)
app.add_typer(mcp_app, name="mcp")

crew_app = typer.Typer(help="Inspect crew lineage.")
app.add_typer(crew_app, name="crew")

access_app = typer.Typer(help="Review cross-team access requests.", invoke_without_command=True)
crew_app.add_typer(access_app, name="access")


def _access_owner(ctx: core.Context) -> None:
    if identity.caller(ctx).origin != "unknown":
        msg = "only the owner may manage access; run this outside a session"
        raise CcError(msg)


@access_app.callback()
def crew_access_command(
    context: typer.Context,
    *,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List requests and grants."""
    if context.invoked_subcommand is not None:
        return
    with _reporting():
        ctx = core.Context.load()
        _access_owner(ctx)
        items = access.listing(ctx)
        if json_output:
            typer.echo(json.dumps(items, indent=2))
        else:
            for item in items:
                typer.echo(
                    f"{item['id']}  {item['status']}  {item['caller']} -> "
                    f"{item['team_root']}  {item['scopes']}  expires {item['expires_at']}"
                )
            if not items:
                typer.echo("no access requests")


def _access_decide(
    key: str, kind: Literal["grant", "deny", "revoke"], ttl: int | None = None
) -> None:
    with _reporting():
        ctx = core.Context.load()
        try:
            who = identity.caller(ctx)
        except CcError as error:
            access.audit_failure(ctx, kind, "unknown", key, error)
            raise
        if who.origin != "unknown":
            msg = "only the owner may manage access; run this outside a session"
            error = CcError(msg)
            access.audit_failure(ctx, kind, core.caller_label(who), key, error)
            raise error
        row = access.decide(ctx, key, kind, ttl)
        typer.echo(f"{row['id']} {kind}")


@access_app.command("grant")
def crew_access_grant(
    key: str, *, ttl: Annotated[int | None, typer.Option("--ttl")] = None
) -> None:
    """Grant a request."""
    _access_decide(key, "grant", ttl)


@access_app.command("deny")
def crew_access_deny(key: str) -> None:
    """Deny a request."""
    _access_decide(key, "deny")


@access_app.command("revoke")
def crew_access_revoke(key: str) -> None:
    """Revoke a grant."""
    _access_decide(key, "revoke")


def _approval_owner(ctx: core.Context) -> None:
    who = identity.caller(ctx)
    if who.origin != "unknown" or who.uuid is not None:
        msg = "owner approval requires a CLI outside a Claude session"
        raise CcError(msg)


@crew_app.command("_approval-hook", hidden=True)
def crew_approval_hook() -> None:
    """Handle a Claude PermissionRequest, leaving failures to the normal prompt."""
    try:
        decision = approvals.hook(core.Context.load(), json.load(sys.stdin))
        if decision is not None:
            typer.echo(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PermissionRequest",
                            "decision": decision,
                        }
                    }
                )
            )
    except Exception:
        return


@crew_app.command("approvals")
def crew_approvals_command(*, json_output: Annotated[bool, typer.Option("--json")] = False) -> None:
    """List permission requests and their recent decisions."""
    with _reporting():
        ctx = core.Context.load()
        _approval_owner(ctx)
        items = approvals.list_requests(ctx, ctx.config.crew.approval_timeout_s)
        if json_output:
            typer.echo(json.dumps(items, indent=2))
        else:
            for item in items:
                typer.echo(
                    f"{str(item['id'])[:8]}  {item['status']}  {item['child']}  {item['tool_name']}"
                )
            if not items:
                typer.echo("no approval requests")


@crew_app.command("approve")
def crew_approve_command(ref: str) -> None:
    """Approve a permission request as the owner."""
    with _reporting():
        ctx = core.Context.load()
        _approval_owner(ctx)
        item = approvals.decide(ctx, ref, "approved", "owner", ctx.config.crew.approval_timeout_s)
        typer.echo(f"approved {item['id']}")


@crew_app.command("deny")
def crew_deny_command(ref: str, *, reason: Annotated[str, typer.Option("--reason")] = "") -> None:
    """Deny a permission request as the owner."""
    with _reporting():
        ctx = core.Context.load()
        _approval_owner(ctx)
        item = approvals.decide(
            ctx, ref, "denied", "owner", ctx.config.crew.approval_timeout_s, reason
        )
        typer.echo(f"denied {item['id']}")


@crew_app.command("repair")
def crew_repair_command(
    sender: Annotated[
        str,
        typer.Argument(
            help="The sender: `cli`, a session uuid or name, or the file name from `ccs doctor`."
        ),
    ],
) -> None:
    """Repair a damaged send limit file: keep a copy, then make the sender wait a full minute.

    Owner only. This version refuses every send from the sender for a full minute whatever limit
    it is configured with. A ccs that predates this only counts the rows the repair leaves, one per
    send allowed by the limit in force when you ran it, so it waits a full minute only if its own
    limit is no higher. Like every send limit it runs on the clock: a jump forward ends the wait
    early, and a row dated more than a minute ahead counts as damage.
    """
    with _reporting():
        ctx = core.Context.load()
        who = identity.caller(ctx)
        if who.origin != "unknown" or who.uuid is not None:
            msg = "only the owner may repair a send limit; run this outside a session"
            raise CcError(msg)
        result = mailbox.repair_throttle(ctx, sender)
    if result.state == "repaired":
        typer.echo(f"repaired {result.path}")
        typer.echo(f"kept the damaged file as {result.copy}")
        typer.echo("the sender can send again after waiting a full minute")
    elif result.state == "healthy":
        typer.echo(f"{result.path} is healthy; nothing changed")
    else:
        typer.echo(f"{result.path} does not exist; nothing to repair")


@crew_app.command("pending")
def crew_pending_command(
    *,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List open crew approvals."""
    with _reporting():
        ctx = core.Context.load()
        who = identity.caller(ctx)
        items = escalation.pending(
            ctx, identity.Caller(None, "cli", "env") if who.origin == "unknown" else who
        )
        if json_output:
            typer.echo(json.dumps(items, indent=2))
        else:
            for item in items:
                typer.echo(
                    f"{item['name']}  parent: {item['parent'] or '-'}  age: {item['age']}\n"
                    f"{item['request']}\n{item['attach_cmd']}"
                )
            if not items:
                typer.echo("no pending approvals")


@crew_app.command("spawn")
def crew_spawn_command(
    task: str,
    *,
    name: Annotated[str, typer.Option("--name")] = "",
    done_when: Annotated[str, typer.Option("--done-when")] = "",
    context: Annotated[str, typer.Option("--context")] = "",
    deliver: Annotated[str, typer.Option("--deliver")] = "",
    workspace: Annotated[
        Literal["parent", "worktree", "dir"], typer.Option("--workspace")
    ] = "parent",
    base: Annotated[str, typer.Option("--base")] = "",
    directory: Annotated[str, typer.Option("--dir")] = "",
    perm: Annotated[str | None, typer.Option("--perm")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    effort: Annotated[str | None, typer.Option("--effort")] = None,
    agent: Annotated[str | None, typer.Option("--agent")] = None,
    independent: Annotated[bool, typer.Option("--independent")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Delegate TASK to a detached crew session."""
    request = core.CrewSpawnRequest(
        task,
        name,
        done_when,
        context,
        deliver,
        workspace,
        base,
        directory,
        perm,
        model,
        effort,
        agent,
        independent,
        account=root_options.current().account,
    )
    with _reporting():
        ctx = core.Context.load()

        def spawning_caller() -> identity.Caller:
            who = identity.caller(ctx)
            return identity.Caller(None, "cli", "env") if who.origin == "unknown" else who

        result = core.crew_spawn(ctx, spawning_caller, request)
        if json_output:
            data = _started(result.started)
            data["crew"] = result.crew
            typer.echo(json.dumps(data, indent=2))
        else:
            _print_started(result.started)
            typer.echo(f"  brief:  {result.crew['brief_path']}")


@crew_app.command("tree")
def crew_tree_command(
    session: Annotated[str | None, typer.Argument()] = None,
    *,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show every team, or one session and its descendants."""
    with _reporting():
        trees = core.crew_tree(_load(), session)
        typer.echo(
            core.serialize_crew_tree(trees, indent=2)
            if json_output
            else core.format_crew_tree(trees)
        )


@crew_app.command("send")
def crew_send_command(
    to: str,
    text: Annotated[str, typer.Argument()] = "",
    *,
    on_stopped: str = "refuse",
    reply_to: str = "",
) -> None:
    """Send durable crew mail, reading stdin when TEXT is omitted."""
    with _reporting():
        ctx = _load()
        if ctx.only and (to in {"parent", "team"} or to.startswith("room:")):
            msg = f"{to} is not a session on {ctx.only}; run it without --account {ctx.only}"
            raise CcError(msg)
        modes: dict[str, Literal["refuse", "resume", "queue"]] = {
            "refuse": "refuse",
            "resume": "resume",
            "queue": "queue",
        }

        def caller() -> identity.Caller:
            who = identity.caller(ctx)
            if on_stopped not in modes:
                msg = "choose refuse, resume or queue"
                raise CcError(msg)
            return identity.Caller(None, "cli", "env") if who.origin == "unknown" else who

        mode = modes.get(on_stopped, "refuse")
        typer.echo(
            json.dumps(
                mailbox.send(
                    ctx,
                    caller,
                    to,
                    text or sys.stdin.read(),
                    mode,
                    reply_to,
                )
            )
        )


@crew_app.command("rooms")
def crew_rooms_command() -> None:
    """List open crew rooms."""
    with _reporting():
        ctx = core.Context.load()
        typer.echo(json.dumps(rooms.list_rooms(ctx, identity.caller(ctx)), indent=2))


@crew_app.command("room")
def crew_room_command(
    room: str,
    action: Annotated[str, typer.Argument()] = "",
    text: Annotated[str, typer.Argument()] = "",
) -> None:
    """Show a room or send a message as a room member."""
    with _reporting():
        ctx = core.Context.load()
        who = identity.caller(ctx)
        if action == "send":
            typer.echo(json.dumps(mailbox.send(ctx, who, f"room:{room}", text)))
        elif action:
            msg = "unknown room action; use send TEXT"
            raise CcError(msg)
        else:
            if who.uuid:
                rooms.require_session(ctx, who)
            data = rooms.read(ctx, room)
            if data is None:
                msg = "room does not exist; join it first"
                raise CcError(msg)
            typer.echo(json.dumps({**data, "messages": rooms.history(ctx, room)[-20:]}, indent=2))


@crew_app.command("inbox")
def crew_inbox_command(session: Annotated[str, typer.Argument()] = "") -> None:
    """Read a managed session's mail without marking it read."""
    with _reporting():
        ctx = _load()
        who = identity.caller(ctx)
        if ctx.only:  # a session's own inbox, only when it is on that account
            session = session or who.uuid or ""
        if not session and not who.uuid:
            msg = "owner must specify a session"
            raise CcError(msg)
        uuid = mailbox.resolve(ctx, sessions.read(ctx.paths), session) if session else who.uuid
        if uuid is None:
            msg = "owner must specify a session"
            raise CcError(msg)
        if who.uuid and who.uuid != uuid:
            msg = "session callers may only read their own inbox; specify your session"
            raise CcError(msg)
        if who.uuid:
            mailbox.validate_caller(ctx, sessions.read(ctx.paths), who)
        typer.echo(
            json.dumps(mailbox.inbox(ctx, uuid, unread_only=False, mark_read=False), indent=2)
        )


@crew_app.command("replies")
def crew_replies_command(
    session: str,
    n: Annotated[int, typer.Option("-n")] = 1,
    *,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show the last assistant replies."""
    with _reporting():
        ctx = _load()
        who = identity.caller(ctx)
        data = results.replies(
            ctx, identity.Caller(None, "cli", "env") if who.origin == "unknown" else who, session, n
        )
        if json_output:
            typer.echo(json.dumps(data, indent=2))
        else:
            for reply in data["replies"]:
                typer.echo(reply["text"])


@crew_app.command("log")
def crew_log_command(
    *,
    follow: bool = False,
    since: str = "",
    kind: Annotated[list[str] | None, typer.Option("--kind")] = None,
) -> None:
    """Read or follow crew audit events."""
    with _reporting():
        ctx = core.Context.load()
        who = identity.caller(ctx)
        if who.origin == "unknown":
            who = identity.Caller(None, "cli", "env")
        while True:
            page = results.events(ctx, who, since, kind)
            for event in page["events"]:
                typer.echo(json.dumps(event))
            previous = since
            since = str(page["cursor"])
            if not follow:
                if since == previous or not page["events"]:
                    break
            elif since == previous:
                time.sleep(2)


@mcp_app.callback()
def mcp(ctx: typer.Context) -> None:
    """Serve the same operations as MCP tools over stdio (`ccs mcp install` registers it)."""
    if ctx.invoked_subcommand is None:
        # Here, not at the top: the server (fastmcp, mcp, pydantic) is most of an import's cost.
        from agent_sessions.mcp_server import server

        server.run()


@mcp_app.command("install")
def mcp_install(
    *,
    account: Annotated[
        str,
        typer.Option(
            "--account",
            autocompletion=_complete_account,
            help="Register on this account (\\[accounts]).",
        ),
    ] = "",
    all_accounts: Annotated[bool, typer.Option("--all", help="Register on every account.")] = False,
) -> None:
    """Register this server with claude as `<PATH ccs> mcp` (user scope); safe to re-run.

    Each account's `cc` registration is left alone when it already runs the PATH ccs
    (`~/.local/bin/ccs`, symlink kept), replaced when it runs anything else, added when missing.
    """
    if not all_accounts:
        account = account or root_options.current().account
    with _reporting():
        lines = core.mcp_install(core.Context.load(), account=account, all_accounts=all_accounts)
    typer.echo("\n".join(lines))


account_app = typer.Typer(
    name="account",
    help="Several Claude accounts: add, remove, log in, check, list, the default override.",
    no_args_is_help=True,
)
app.add_typer(account_app, name="account")


def _account_ls(
    *, as_json: Annotated[bool, typer.Option("--json", help="JSON (no identity fields).")] = False
) -> None:
    """Every account: login, fingerprint, live sessions, and the default override."""
    with _reporting():
        report = account_ops.account_list(core.Context.load())
    if as_json:
        typer.echo(json.dumps(report.as_dict(), indent=2))
    else:
        typer.echo(account_ops.format_accounts(report))


account_app.command("ls")(_account_ls)
account_app.command("list", hidden=True)(_account_ls)


@account_app.command("add")
def account_add(
    name: Annotated[str, typer.Argument(metavar="NAME")],
    *,
    config_dir: Annotated[
        str, typer.Option("--config-dir", help="The account's directory, e.g. ~/.claude-sub2.")
    ],
) -> None:
    """Create an account's directory (0700) and its links to ~/.claude's configuration."""
    with _reporting():
        lines = account_ops.account_add(core.Context.load(), name, config_dir)
    typer.echo("\n".join(lines))


@account_app.command("rm")
def account_rm(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
) -> None:
    """Remove the links ccs made in an account's folder, and say what to take out of the config.

    ccs never writes config.toml: NAME stays configured until its entry is taken out (at its source
    when another tool renders the file). Refuses, changing nothing, while a session or the default
    override uses the account or that cannot be told. Never touches the folder, its login or
    history, or the Keychain. Safe to run again; exits 1 when a link could not be handled.
    """
    with _reporting():
        result = account_remove.account_rm(core.Context.load(), name)
    typer.echo("\n".join(result.lines))
    if not result.done:
        raise typer.Exit(EXIT_ERROR)


@account_app.command("login")
def account_login(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
) -> None:
    """Run Claude's own login (`claude auth login --claudeai`) as NAME, then pin the login."""
    if not _has_tty():
        msg = "logging in needs a terminal"
        raise typer.BadParameter(msg)
    with _reporting():
        report = account_ops.account_login(core.Context.load(), name)
    _print_status(report)


@account_app.command("status")
def account_status(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
    *,
    repin: Annotated[
        bool, typer.Option("--repin", help="Pin the current login (after a deliberate re-login).")
    ] = False,
) -> None:
    """Check one account's login, directory and fingerprint; the first check pins the login."""
    with _reporting():
        report = account_ops.account_status(core.Context.load(), name, repin=repin)
    _print_status(report)


def _print_status(report: account_ops.StatusReport) -> None:
    typer.echo(f"{report.name}:")
    for line in report.lines:
        typer.echo(f"   {line}")
    for problem in report.problems:
        typer.echo(f"!! {problem}")
    if report.problems:
        raise typer.Exit(EXIT_PROBLEMS)


@account_app.command("relink")
def account_relink(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
) -> None:
    """Recreate an account's missing configuration links (never replaces a plain file)."""
    with _reporting():
        lines = account_ops.account_relink(core.Context.load(), name)
    typer.echo("\n".join(lines))


@account_app.command("use")
def account_use(
    target: Annotated[
        str | None, typer.Argument(metavar="[ACCOUNT|POOL]", autocompletion=_complete_target)
    ] = None,
    *,
    for_: Annotated[
        str | None, typer.Option("--for", help="For a while: 5h, 90m, 1h30m, 2d.")
    ] = None,
    until: Annotated[
        str | None, typer.Option("--until", help="Until HH:MM (next one) or an ISO date-time.")
    ] = None,
    clear: Annotated[bool, typer.Option("--clear", help="Remove the override.")] = False,
) -> None:
    """New sessions go to ACCOUNT (or POOL) for a while, then back to the usual rules.

    It outranks a repo's .cc.toml but never `--account`, and never moves a running session.
    Without --for or --until it lasts until `--clear`. With no argument it shows the override.
    """
    with _reporting():
        _, line = account_ops.account_use(
            core.Context.load(), target, for_=for_, until=until, clear=clear
        )
    typer.echo(line)


@account_app.command("aliases")
def account_aliases(
    *,
    check: Annotated[
        bool, typer.Option("--check", help="Change nothing; exit 3 when a shim is out of sync.")
    ] = False,
) -> None:
    r"""The `\[aliases]` (and `cli_alias`) commands: each one's arguments, status and shim.

    Every ccs run writes missing shims, rewrites changed ones and removes ones no longer
    configured; this shows the result. A file ccs did not write is never touched (a collision).
    """
    executable = aliases.running_executable()
    if executable is None:
        typer.echo("error: run the installed ccs command, not `python -m`", err=True)
        raise typer.Exit(EXIT_ERROR)
    home = Path.home()
    with _reporting():
        shims = aliases.sync(load_config(home), home, executable, write=not check)
    typer.echo(aliases.format_shims(shims))
    if not all(shim.in_sync for shim in shims):
        raise typer.Exit(EXIT_PROBLEMS)


usage_app = typer.Typer(
    name="usage",
    help="How much usage each Claude account has left, from the statusline and your own marks.",
    invoke_without_command=True,
)
app.add_typer(usage_app, name="usage")


@usage_app.callback()
def usage_command(
    ctx: typer.Context,
    *,
    as_json: Annotated[bool, typer.Option("--json", help="JSON.")] = False,
) -> None:
    """Each account's usage evidence: available, cooling until when, unknown or cannot tell.

    Evidence is the two usage windows (5-hour, 7-day: percent used and reset time) that a
    statusline passes to `ccs usage ingest`, and the cooldowns you mark. No evidence is
    "unknown", never "available". `[accounts] limit_percent` is the percent at which a window
    counts as cooling. Pools skip a cooling account; `ccs list` names it. For a pool with
    `choose = "quota"` it also shows the order a new session would use, and why (from local
    files only, with no login check: a signed-out account can show first while a start skips it).
    """
    if ctx.invoked_subcommand is not None:
        return
    with _reporting():
        config, state_dir = usage.load(Path.home())
        now = datetime.now(UTC)
        rows = usage.report(config, state_dir, now)
        orders = accounts.quota_orders(config, state_dir, now)
    if as_json:
        typer.echo(
            json.dumps(
                [
                    {**row.as_dict(), "quota": accounts.quota_fields(orders, row.account)}
                    for row in rows
                ],
                indent=2,
            )
        )
    else:
        typer.echo(usage.format_rows(rows))
        if orders:
            typer.echo("\n" + accounts.format_orders(orders))


@usage_app.command("ingest", hidden=True)
def usage_ingest(
    *,
    exit_status: Annotated[
        bool, typer.Option("--exit-status", help="Exit 3 when nothing was stored (still silent).")
    ] = False,
) -> None:
    """Read one statusline JSON on stdin and keep its usage windows. Prints nothing, exits 0."""
    usage.ingest_main(exit_status=exit_status)


@usage_app.command("mark")
def usage_mark(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
    *,
    until: Annotated[
        str | None,
        typer.Option("--until", help="Until HH:MM (next one) or an ISO date-time; default 5h."),
    ] = None,
) -> None:
    """Mark NAME as cooling until a time (default 5 hours from now), as if it had hit its limit.

    A mark and a window from the statusline can both apply: the later end counts. A new mark
    replaces the old one.
    """
    now = datetime.now().astimezone()
    with _reporting():
        end = accounts.parse_until(until, now) if until else now + usage.DEFAULT_MARK
        usage.mark(*usage.load(Path.home()), name, end, now)
    typer.echo(f"{name}: cooling until {end:%Y-%m-%d %H:%M} (marked)")


@usage_app.command("clear")
def usage_clear(
    name: Annotated[str, typer.Argument(metavar="NAME", autocompletion=_complete_account)],
) -> None:
    """Forget everything known about NAME's usage: its windows and its mark.

    The next statusline sample from a session on NAME brings its windows back.
    """
    with _reporting():
        removed = usage.clear(*usage.load(Path.home()), name)
    typer.echo(f"{name}: usage evidence cleared" if removed else f"{name}: no usage evidence")


@app.command(
    "heavy",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        "help_option_names": [],
    },
)
def heavy_command(ctx: typer.Context) -> None:
    """Run COMMAND once a machine-wide heavy-job slot is free; with no COMMAND, list who has them.

    `ccs heavy [--max-wait SECONDS] -- COMMAND ARGS…` waits its turn, says who holds the slot, then
    becomes COMMAND: its exit status, signals, terminal and folder are its own. `ccs heavy [--json]`
    lists the holders and waiters. The config's `slots` under `heavy` is how many run at once.
    """
    heavy.main(ctx.args)


webhook_app = typer.Typer(
    name="webhook",
    help="The webhook targets `ccs supervise` posts the session listing to.",
)
app.add_typer(webhook_app, name="webhook")


@webhook_app.command("test")
def webhook_test(
    name: Annotated[str, typer.Argument(metavar="NAME", help="A webhook entry's name.")],
    *,
    show: Annotated[
        bool, typer.Option("--print", help="Print the document and send nothing.")
    ] = False,
) -> None:
    """Send one `test` document to a target now, once, and say how it went.

    The document is the current listing, cut the way the target's entry says: exactly what a
    delivery would carry. Exits 1 when it was not delivered. Nothing is retried or recorded.
    """
    from agent_sessions import webhooks

    with _reporting():
        context = core.Context.load()
        target = webhooks.find(context, name)
        if show:
            typer.echo(
                json.dumps(webhooks.render(target, webhooks.listing_item(context)), indent=2)
            )
            return
        started = time.monotonic()
        outcome = webhooks.deliver_test(context, name)
    took = f"{time.monotonic() - started:.2f}s"
    if outcome.ok:
        typer.echo(f"{target.name} ({target.origin}): delivered (HTTP {outcome.status}) in {took}")
        return
    typer.echo(f"{target.name} ({target.origin}): not delivered: {outcome.reason}", err=True)
    raise typer.Exit(EXIT_ERROR)


@webhook_app.command("status")
def webhook_status(
    *, as_json: Annotated[bool, typer.Option("--json", help="JSON.")] = False
) -> None:
    """Each target's last success and last failure, as the running supervisor recorded them."""
    from agent_sessions import webhooks

    with _reporting():
        rows = webhooks.status(core.Context.load())
    typer.echo(json.dumps(rows, indent=2) if as_json else webhooks.format_status(rows))


@webhook_app.command("schema")
def webhook_schema() -> None:
    """Print the JSON Schema of the document a target receives."""
    from agent_sessions import webhooks

    typer.echo(json.dumps(webhooks.PAYLOAD_SCHEMA, indent=2))


@app.command("shell-init")
def shell_init_command() -> None:
    """Print the zsh init file: completion for ccs, cc and each alias, no Python per TAB.

    ccs keeps the same text in ~/.cache/ccs/init.zsh, so `.zshrc` can source that instead.
    """
    executable = aliases.own_ccs(aliases.running_executable())
    with _reporting():
        config = load_config(Path.home())
    text = shell_init.render(
        _command_tree(),
        str(executable) if executable else shell_init.NAME,
        aliases.configured(config),
        __version__,
    )
    sys.stdout.write(text)


root_options.enforce(app)

# Every command name, hidden aliases included (a test keeps this equal to what is registered).
COMMANDS = frozenset(
    {
        "new",
        "attach",
        "a",
        "stop",
        "list",
        "ls",
        "claude",
        "mcp",
        "crew",
        "resume",
        "r",
        "restore",
        "move",
        "tmux",
        "bg",
        "adopt",
        "doctor",
        "peek",
        "send",
        "rename",
        "heal",
        "restart",
        "keep",
        "supervise",
        "account",
        "_preview",
        "_key",
        "_lines",
        "_help",
        "_exec",
        "shell-init",
        "heavy",
        "usage",
        "webhook",
    }
)


def _command_tree() -> TyperGroup:
    """The app's Click command tree, which the zsh completion is written from."""
    command = typer.main.get_command(app)
    if not isinstance(command, TyperGroup):  # pragma: no cover - the app is always a group
        msg = "the command tree is not a group"
        raise TypeError(msg)
    return command


def _refresh_init(run: aliases.Run) -> list[str]:
    """Rewrite the cached zsh init file when its text would change; problems back as lines.

    It names `aliases.path_ccs()`, the ccs a TAB reaches by PATH (as the MCP registration does),
    never a uv tool venv's own path, and only when that is this very program: otherwise (another
    `ccs` earlier on PATH) the one running, `run.executable` (`aliases.own_ccs`).
    """
    executable = aliases.own_ccs(run.executable) or run.executable
    path = shell_init.cache_path(run.home)
    text = shell_init.render(
        _command_tree(), str(executable), aliases.configured(run.config), __version__
    )
    try:
        shell_init.write(path, text)
    except OSError as error:
        return [f"zsh init {path}: {error.strerror or error}"]
    return []


def entry() -> None:
    """The `ccs` console script: `app`, after the `ccs DIR` rewrite, the shims and the zsh init."""
    if sys.argv[1:2] == ["heavy"]:
        # Before anything else is set up: the wrapped command must not wait for, or fail on, ccs's
        # own housekeeping, and its environment stays exactly as it was.
        heavy.main(sys.argv[2:])
        return
    if sys.argv[1:3] == ["usage", "ingest"]:
        # Called from a statusline on every redraw: no housekeeping that could print or cost time.
        usage.ingest_main(exit_status="--exit-status" in sys.argv[3:])
        return
    process.forget_leave_marker()  # before anything starts: only this ccs may set the marker
    argv = root_options.name_the_account(rewrite_argv(sys.argv[1:], COMMANDS))
    command = argv[root_options.scan(argv).command :]
    # `account aliases` shows its own sync. The cached zsh init file is kept in the same step, by
    # the same rules (`aliases.this_run`, which also skips a completion request).
    if command[:2] != ["account", "aliases"]:
        if command[:1] == ["mcp"]:
            # stdout is the MCP server's JSON-RPC stream: nothing may reach it, and no error in
            # this housekeeping may keep the server from starting.
            try:
                _sync_own_files()
            except Exception as error:
                sys.stderr.write(f"ccs: skipped the shim and zsh init sync: {error!r}\n")
        else:
            _sync_own_files()
    unknown = "" if aliases.completing() else root_options.unknown_option(argv)
    if unknown:
        typer.echo(f"error: {unknown}", err=True)
        sys.exit(root_options.EXIT_USAGE)
    app(argv)


def _sync_own_files() -> None:
    """Bring the shims and the zsh init file up to date (`aliases.this_run`); problems to stderr."""
    run = aliases.this_run()
    if run is not None:
        for line in aliases.sync_run(run):
            typer.echo(f"ccs: {line} (see `ccs account aliases`)", err=True)
        for line in _refresh_init(run):
            typer.echo(f"ccs: {line}", err=True)
