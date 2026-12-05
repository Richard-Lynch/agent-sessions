"""The `ccs` command line: a thin Typer wrapper over `agent_sessions.core`.

`ccs` alone (or `ccs DIR`) is `ccs new` in that directory, attached. Interactive-only actions
(attach, `ccs claude`) exec `claude` and need a terminal; everything else prints and exits.
"""

import json
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from agent_sessions import __version__, core
from agent_sessions.errors import CcError, SourceUnreadableError
from agent_sessions.mcp_server import server

EXIT_ERROR = 1
EXIT_UNREADABLE = 2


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
    for note in result.notes:
        typer.echo(note)
    typer.echo(
        f"{result.outcome}: {result.session.name} ({result.session.id}) in {result.work_dir}"
    )
    typer.echo(f"  phone:  {result.link or 'not seen yet; `ccs list` shows RC once it connects'}")
    typer.echo(f"  attach: ccs attach {result.session.name}")
    typer.echo(f"  debug:  {result.debug_log}")
    if result.attach:
        _exec(result.attach)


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
def stop(session: SessionRef) -> None:
    """Stop a background session (`claude stop <id>`); its conversation is kept."""
    with _reporting():
        stopped = core.stop_session(core.Context.load(), session)
    typer.echo(f"stopped {stopped.name} ({stopped.id})")


def _list(
    *,
    plain: Annotated[bool, typer.Option("--plain", help="A table (the default for now).")] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="JSON: sessions and source statuses.")
    ] = False,
    include_all: Annotated[bool, typer.Option("--all", help="Include stopped sessions.")] = False,
) -> None:
    """Every session `claude agents --json` knows, with cc's normalised STATE and RC."""
    del plain
    with _reporting():
        listing = core.list_sessions(core.Context.load(), include_all=include_all)
    if as_json:
        typer.echo(json.dumps(listing.as_dict(), indent=2))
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


@app.command()
def mcp() -> None:
    """Serve the same operations as MCP tools over stdio."""
    server.run()


# Every command name, hidden aliases included (a test keeps this equal to what is registered).
COMMANDS = frozenset({"new", "attach", "a", "stop", "list", "ls", "claude", "mcp"})


def entry() -> None:
    """The `ccs` console script: `app`, after the `ccs DIR` rewrite."""
    app(rewrite_argv(sys.argv[1:], COMMANDS))
