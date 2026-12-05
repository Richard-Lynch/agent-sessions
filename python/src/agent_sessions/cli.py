"""The `ccs` command line: a thin Typer wrapper over `agent_sessions.core`.

`ccs` alone (or `ccs DIR`) is `ccs new` in that directory, attached. Interactive-only actions
(attach, `ccs claude`) exec `claude` and need a terminal; everything else prints and exits.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from agent_sessions import __version__, core
from agent_sessions.errors import CcError, NotConfirmedError, SourceUnreadableError
from agent_sessions.mcp_server import server

EXIT_ERROR = 1
EXIT_UNREADABLE = 2
EXIT_PROBLEMS = 3


def _looks_like_dir(word: str) -> bool:
    return not word.startswith("-") and (
        "/" in word or word in {".", "..", "~"} or Path(word).expanduser().exists()
    )


# The callback's options, so `rewrite_argv` can step over them: flags take no value, these do.
_TOP_LEVEL_VALUE_OPTIONS = frozenset({"-n", "--name"})


def rewrite_argv(argv: list[str], commands: frozenset[str]) -> list[str]:
    """`ccs [top-level options] DIR …` becomes `ccs [options] new DIR …` when DIR is not a command.

    So `cc ~/code/x` opens a session there and `cc -d ~/code/x -n t1` starts one detached. Anything
    that already names a command, or starts with an unknown option, is left alone.
    """
    i = 0
    while i < len(argv):
        word = argv[i]
        if word in _TOP_LEVEL_VALUE_OPTIONS:
            i += 2
            continue
        if word.startswith("-"):
            i += 1
            continue
        if word not in commands and _looks_like_dir(word):
            return [*argv[:i], "new", *argv[i:]]
        return argv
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
    except SourceUnreadableError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(EXIT_UNREADABLE) from error
    except NotConfirmedError as error:
        typer.echo(f"not confirmed: {error}", err=True)
        raise typer.Exit(EXIT_PROBLEMS) from error
    except CcError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(EXIT_ERROR) from error


def _has_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _exec(argv: list[str]) -> None:
    """Replace this process with `argv` (tests swap this out)."""
    sys.stdout.flush()
    os.execv(argv[0], argv)


def _complete_session(incomplete: str) -> list[str]:
    return core.completion_names(incomplete)


SessionRef = Annotated[
    str, typer.Argument(help="A session's name or id.", autocompletion=_complete_session)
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
    ctx.obj = {"detach": detach, "name": name}
    if ctx.invoked_subcommand is None:
        new(ctx, None, None, name=name, detach=detach)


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
def new(  # ruff: ignore[too-many-arguments] one keyword per flag, packed into a NewRequest
    ctx: typer.Context,
    dir_word: Annotated[
        str | None,
        typer.Argument(
            metavar="[DIR]", help="A path, a name under [new] code_dir, owner/repo or a git URL."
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
    worktree: Annotated[str, typer.Option("--worktree", "-w", help="claude --worktree NAME.")] = "",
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
) -> None:
    """Start a background session (`claude --bg --remote-control --name …`), then attach to it.

    Raw `claude` arguments go after `--`; the ones cc sets itself are refused.
    """
    top: dict[str, object] = ctx.find_root().obj or {}
    detach = detach or bool(top.get("detach"))
    name = name or str(top.get("name") or "")
    if perm and danger:
        msg = "--perm and --danger cannot be combined; pass one"
        raise typer.BadParameter(msg)
    dir_word, prompt_text, extra = _split_words(dir_word, prompt, ctx.args)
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
        worktree=worktree,
        trust=trust,
        extra=extra,
    )
    with _reporting():
        result = core.new_session(core.Context.load(), request)
    _report_started(result)


def _report_started(result: core.NewResult) -> None:
    """What `new`, `resume` and `adopt` print, then the attach exec unless detached."""
    for note in result.notes:
        typer.echo(note)
    typer.echo(
        f"{result.outcome}: {result.session.name} ({result.session.id}) in {result.work_dir}"
    )
    typer.echo(f"  phone:  {result.link or 'not seen yet; `ccs list` shows RC once it connects'}")
    typer.echo(f"  attach: ccs attach {result.session.name or result.session.id}")
    typer.echo(f"  debug:  {result.debug_log}")
    if result.attach:
        _exec(result.attach)


def _resume(
    session: SessionRef,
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
) -> None:
    """Bring a stopped session back under the same id (`claude --bg --resume <uuid>`), then attach.

    A bare resume reuses the options claude saved; `--fork` passes new ones, which makes a copy.
    The folder must be trusted or listed in trusted-dirs; `--trust` approves it.
    """
    if not detach and not _has_tty():
        msg = "attaching needs a terminal; pass -d/--detach"
        raise typer.BadParameter(msg)
    request = core.NewRequest(name=name, detach=detach, permission=perm) if fork else None
    with _reporting():
        result = core.resume_session(
            core.Context.load(), session, detach=detach, fork=request, trust=trust
        )
    _report_started(result)


app.command("resume")(_resume)
app.command("r", hidden=True)(_resume)


@app.command()
def adopt(  # ruff: ignore[too-many-arguments] one keyword per flag
    ctx: typer.Context,
    target: Annotated[
        str | None, typer.Argument(metavar="[NAME|PID]", help="An interactive session.")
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
            entries = core.drain_legacy(
                core.Context.load(), manifest, retry=retry, force=force, trust=trust
            )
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
    context = core.Context.load()
    with _reporting():
        found = core.resolve_adoptable(target, context.read())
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


def _attach(session: SessionRef) -> None:
    """Open the session in this terminal: `claude attach <id>`. Ctrl+Z returns; it keeps running."""
    if not _has_tty():
        msg = "attach needs a terminal (peek and send are not built yet)"
        raise typer.BadParameter(msg)
    with _reporting():
        argv = core.attach_argv(core.Context.load(), session)
    _exec(argv)


app.command("attach")(_attach)
app.command("a", hidden=True)(_attach)


@app.command()
def stop(
    session: SessionRef,
    *,
    force: Annotated[
        bool, typer.Option("--force", help="A keepalive session too: pauses its supervision first.")
    ] = False,
) -> None:
    """Stop a background session (`claude stop <id>`); its conversation is kept."""
    with _reporting():
        stopped = core.stop_session(core.Context.load(), session, force=force)
    typer.echo(f"stopped {stopped.name} ({stopped.id})")


@app.command()
def heal(session: SessionRef) -> None:
    """Reconnect Remote Control: respawn when idle and unattached, else type /remote-control.

    Reports healed only on a fresh heartbeat; otherwise "cannot verify" and exit 3.
    """
    with _reporting():
        result = core.heal_session(core.Context.load(), session)
    typer.echo(
        f"healed {result.session.name} ({result.session.id}): {result.step}, {result.evidence}"
    )


@app.command()
def restart(
    session: SessionRef,
    *,
    force: Annotated[bool, typer.Option("--force", help="Even mid-turn or attached.")] = False,
    fresh: Annotated[
        bool,
        typer.Option("--fresh", help="Stop, then a NEW session with the same name and options."),
    ] = False,
) -> None:
    """`claude respawn <id>`: same conversation, current binary, Remote Control reconnects."""
    with _reporting():
        result = core.restart_session(core.Context.load(), session, force=force, fresh=fresh)
    if isinstance(result, core.NewResult):
        _report_started(result)
    else:
        typer.echo(f"respawned {result.name} ({result.id})")


@app.command()
def keep(
    entry: Annotated[str, typer.Argument(metavar="NAME", help="A keepalive key or name.")],
    state: Annotated[str | None, typer.Argument(metavar="[on|off]")] = None,
) -> None:
    """Show or change whether `ccs supervise` keeps a keepalive entry alive."""
    if state not in {None, "on", "off"}:
        msg = "state must be `on` or `off`"
        raise typer.BadParameter(msg)
    with _reporting():
        status = core.keep(core.Context.load(), entry, on=None if state is None else state == "on")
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
    from agent_sessions import supervise as loop  # ruff: ignore[import-outside-top-level] only this command needs the loop

    raise typer.Exit(loop.run(context, once=once, tick=float(context.config.supervise.tick)))


def _fzf() -> str | None:
    return shutil.which("fzf")


def picker_lines(listing: core.Listing) -> list[str]:
    """One fzf line per session: name, state, where, repo, then the id (the key) last."""
    return [
        f"{row.session.name or '(unnamed)'}\t{row.session.state.value}\t{row.where}\t"
        f"{Path(row.session.cwd).name}\t{row.session.ref}"
        for row in listing.rows
    ]


def run_picker(listing: core.Listing, fzf: str, claude_exe: str) -> tuple[str, str] | None:
    """The fzf picker over the listing: (key, session ref), or None when cancelled."""
    lines = picker_lines(listing)
    if not lines:
        return None
    done = subprocess.run(
        [
            fzf,
            "--delimiter=\t",
            "--with-nth=1,2,3,4",
            "--expect=ctrl-x",
            "--header=enter: attach (resume if stopped)   ctrl-x: stop",
            f"--preview={claude_exe} logs {{5}}",
        ],
        input="\n".join(lines),
        capture_output=True,
        text=True,
        timeout=3600,
        check=False,
    )
    if done.returncode != 0 or not done.stdout.strip():
        return None
    key, _, chosen = done.stdout.partition("\n")
    return key.strip() or "enter", chosen.strip().split("\t")[-1]


def _picked(ctx: core.Context, listing: core.Listing, fzf: str) -> None:
    picked = run_picker(listing, fzf, str(ctx.claude.exe))
    if picked is None:
        return
    key, ref = picked
    row = next((r for r in listing.rows if r.session.ref == ref), None)
    if key == "ctrl-x":
        with _reporting():
            stopped = core.stop_session(ctx, ref)
        typer.echo(f"stopped {stopped.name} ({stopped.id})")
    elif row is not None and row.session.live and row.session.background:
        with _reporting():
            _exec(core.attach_argv(ctx, ref))
    else:
        with _reporting():
            _report_started(core.resume_session(ctx, ref, detach=False))


def _list(
    *,
    plain: Annotated[bool, typer.Option("--plain", help="A table, never the picker.")] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="JSON: sessions and source statuses.")
    ] = False,
    include_all: Annotated[bool, typer.Option("--all", help="Include stopped sessions.")] = False,
) -> None:
    """Every session `claude agents --json` knows, with cc's normalised STATE and RC.

    On a terminal with fzf installed this is a picker: enter attaches, ctrl-x stops.
    """
    with _reporting():
        context = core.Context.load()
        listing = core.list_sessions(context, include_all=include_all)
    fzf = _fzf()
    if as_json:
        typer.echo(json.dumps(listing.as_dict(), indent=2))
    elif not plain and fzf and _has_tty() and listing.rows:
        for name, status in listing.sources.items():
            if status != "ok":
                typer.echo(f"({name}) {status}")
        _picked(context, listing, fzf)
        return
    else:
        typer.echo(core.format_plain(listing))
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
    """Run `claude ARGS…` unchanged (exec)."""
    with _reporting():
        argv = core.Context.load().claude.passthrough_argv(tuple(ctx.args))
    _exec(argv)


@app.command(name="peek")
def peek_command(
    session: SessionRef,
    *,
    lines: Annotated[int, typer.Option("-n", "--lines", help="Rows from the bottom.")] = 40,
    raw: Annotated[bool, typer.Option("--raw", help="The bytes `claude logs` printed.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Rows plus the parsed view.")] = False,
) -> None:
    """The session's screen without attaching: `claude logs`, rendered."""
    with _reporting():
        result = core.peek(core.Context.load(), session, lines=lines)
    if raw:
        sys.stdout.write(result.raw)
    elif as_json:
        typer.echo(json.dumps(result.as_dict(), indent=2))
    else:
        typer.echo("\n".join(result.rows))


@app.command()
def send(
    session: SessionRef,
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
) -> None:
    """Deliver a message: attach privately, type it into an EMPTY input box, confirm, detach.

    Idle and busy sessions take it (claude queues mid-turn input); waiting, shell-mode, stopped
    and unknown ones are refused with the reason. Exit 3 means typed but not confirmed.
    """
    text = message if message is not None else sys.stdin.read()
    if not text.strip():
        msg = "nothing to send (pass MSG or pipe it in)"
        raise typer.BadParameter(msg)
    request = core.SendRequest(
        text=text.rstrip("\n"), enter=not no_enter, force=force, wait_idle=wait_idle, label=label
    )
    with _reporting():
        result = core.send_message(core.Context.load(), session, request)
    typer.echo(f"delivered to {result.session.name} ({result.session.id}): {result.confirmed_by}")


@app.command()
def rename(session: SessionRef, new_name: Annotated[str, typer.Argument(metavar="NEW")]) -> None:
    """Rename a session by typing `/rename NEW` through the send gate (never a keepalive one)."""
    with _reporting():
        result = core.rename_session(core.Context.load(), session, new_name)
    typer.echo(
        f"renamed {result.session.name} ({result.session.id}) -> {new_name}: {result.confirmed_by}"
    )


mcp_app = typer.Typer(
    name="mcp",
    help="Serve the same operations as MCP tools over stdio; `install` registers it with claude.",
    invoke_without_command=True,
)
app.add_typer(mcp_app, name="mcp")


@mcp_app.callback()
def mcp(ctx: typer.Context) -> None:
    """Serve the same operations as MCP tools over stdio (`ccs mcp install` registers it)."""
    if ctx.invoked_subcommand is None:
        server.run()


@mcp_app.command("install")
def mcp_install() -> None:
    """Register this server with claude: `claude mcp add -s user cc -- <abs path>/ccs mcp`."""
    with _reporting():
        command = core.mcp_install(core.Context.load())
    typer.echo(" ".join(command))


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
        "resume",
        "r",
        "adopt",
        "doctor",
        "peek",
        "send",
        "rename",
        "heal",
        "restart",
        "keep",
        "supervise",
    }
)


def entry() -> None:
    """The `ccs` console script: `app`, after the `ccs DIR` rewrite."""
    app(rewrite_argv(sys.argv[1:], COMMANDS))
