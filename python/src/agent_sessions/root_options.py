"""The options before the command: `ccs --account NAME [-w NAME|--no-worktree] COMMAND …`.

An alias such as `cc1` is `ccs --account sub1`, so what a root `--account` means for each command
is decided here, once, in `USES`. No command may ignore it: `enforce` refuses one that cannot be
about a single account, and one nobody has classified yet.
"""

import difflib
import functools
import shlex
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum

import typer

EXIT_USAGE = 2

# The root callback's options, by how many words they take (a test keeps them equal to it).
VALUE_OPTIONS = frozenset({"-n", "--name", "-w", "--worktree", "--account"})
FLAGS = frozenset(
    {
        "-d",
        "--detach",
        "--no-worktree",
        "--version",
        "--install-completion",
        "--show-completion",
        "--help",
    }
)


class Use(StrEnum):
    """What a command does with a root `--account`."""

    RUNS = "runs on it"  # the default for the command's own choice of account
    LIMITED = "limited to it"  # only that account's sessions are listed, offered or named
    REFUSED = "refused"


# Every command that can run, by its words; "" is `ccs` alone. A group that only dispatches
# (`ccs crew`) is not one.
USES: dict[str, Use] = {
    "": Use.RUNS,
    "new": Use.RUNS,
    "claude": Use.RUNS,
    "mcp install": Use.RUNS,
    "account login": Use.RUNS,
    "account status": Use.RUNS,
    "account relink": Use.RUNS,
    "crew spawn": Use.RUNS,
    "list": Use.LIMITED,
    "ls": Use.LIMITED,
    "attach": Use.LIMITED,
    "a": Use.LIMITED,
    "resume": Use.LIMITED,
    "r": Use.LIMITED,
    "restore": Use.LIMITED,
    "stop": Use.LIMITED,
    "peek": Use.LIMITED,
    "send": Use.LIMITED,
    "rename": Use.LIMITED,
    "move": Use.LIMITED,
    "tmux": Use.LIMITED,
    "bg": Use.LIMITED,
    "heal": Use.LIMITED,
    "restart": Use.LIMITED,
    "adopt": Use.LIMITED,
    "keep": Use.LIMITED,
    "crew tree": Use.LIMITED,
    "crew send": Use.LIMITED,
    "crew inbox": Use.LIMITED,
    "crew replies": Use.LIMITED,
    # About ccs itself, or every account at once.
    "mcp": Use.REFUSED,
    "shell-init": Use.REFUSED,
    "supervise": Use.REFUSED,
    "doctor": Use.REFUSED,
    "heavy": Use.REFUSED,
    "account ls": Use.REFUSED,
    "account list": Use.REFUSED,
    "account add": Use.REFUSED,
    "account rm": Use.REFUSED,
    "account use": Use.REFUSED,
    "account aliases": Use.REFUSED,
    "usage": Use.REFUSED,
    "usage mark": Use.REFUSED,
    "usage clear": Use.REFUSED,
    "usage ingest": Use.REFUSED,
    "webhook test": Use.REFUSED,
    "webhook status": Use.REFUSED,
    "webhook schema": Use.REFUSED,
    # About a request, a room or the whole log, none of which belongs to an account.
    "crew pending": Use.REFUSED,
    "crew log": Use.REFUSED,
    "crew rooms": Use.REFUSED,
    "crew room": Use.REFUSED,
    "crew approvals": Use.REFUSED,
    "crew approve": Use.REFUSED,
    "crew deny": Use.REFUSED,
    "crew repair": Use.REFUSED,
    "crew access": Use.REFUSED,
    "crew access grant": Use.REFUSED,
    "crew access deny": Use.REFUSED,
    "crew access revoke": Use.REFUSED,
    # ccs's own helpers: it never runs them with a root account.
    "crew _approval-hook": Use.REFUSED,
    "_exec": Use.REFUSED,
    "_preview": Use.REFUSED,
    "_key": Use.REFUSED,
    "_lines": Use.REFUSED,
    "_help": Use.REFUSED,
}
# `ccs --account NAME account status`: NAME is the argument, unless one is given.
_NAMES_AN_ACCOUNT = frozenset({"login", "status", "relink"})


@dataclass(frozen=True)
class RootOptions:
    """What was given before the command."""

    account: str = ""
    worktree: str = ""
    no_worktree: bool = False
    name: str = ""
    detach: bool = False


_CURRENT: ContextVar[RootOptions | None] = ContextVar("root_options", default=None)


def current() -> RootOptions:
    """This run's root options; the defaults outside one (a direct call)."""
    return _CURRENT.get() or RootOptions()


@contextmanager
def using(options: RootOptions) -> Generator[None]:
    """`options` are `current()` until the run ends."""
    token = _CURRENT.set(options)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def enforce(app: typer.Typer, path: tuple[str, ...] = ()) -> None:
    """Make every command registered under `app` obey `USES` (call it once, when all are)."""
    for command in app.registered_commands:
        if command.callback is not None:
            name = command.name or typer.main.get_command_name(command.callback.__name__)
            command.callback = _guarded(" ".join((*path, name)), command.callback)
    for group in app.registered_groups:
        if group.typer_instance is None or group.name is None:
            continue
        words = (*path, group.name)
        callback = group.typer_instance.registered_callback
        if callback is not None and callback.callback is not None:
            callback.callback = _guarded(" ".join(words), callback.callback)
        enforce(group.typer_instance, words)


def _guarded(command: str, callback: Callable[..., object]) -> Callable[..., object]:
    """`callback`, refusing a root `--account` that `command` does not take."""

    @functools.wraps(callback)
    def run(*args: object, **kwargs: object) -> object:
        # A group's callback also runs before its subcommand, which answers for itself.
        dispatching = any(
            getattr(value, "invoked_subcommand", None) is not None
            for value in (*args, *kwargs.values())
        )
        account = current().account
        if account and not dispatching and USES.get(command, Use.REFUSED) is Use.REFUSED:
            typer.echo(
                f"error: `ccs {command}` is not about one account; "
                f"run it without --account {account}: ccs {command}",
                err=True,
            )
            raise typer.Exit(EXIT_USAGE)
        return callback(*args, **kwargs)

    return run


@dataclass(frozen=True)
class Scan:
    """Where the root options of an argv end, and what they say."""

    command: int  # the index of the first word after them (the argv's length: there is none)
    account: str = ""
    unknown: str = ""  # the first option the root does not have, as typed ("--x" of "--x=1")
    unknown_at: int = 0


def scan(argv: list[str]) -> Scan:
    """Step over the root options as the parser does: `--x v`, `--x=v`, `-nv`, `-dn v`, `--`."""
    account = unknown = ""
    unknown_at = i = 0
    while i < len(argv):
        word = argv[i]
        if word == "--":
            i += 1
            break
        if word == "-" or not word.startswith("-"):
            break
        option, value, wrong = _option(word)
        if wrong and not unknown:
            unknown, unknown_at = wrong, i
        i += 1
        if option in VALUE_OPTIONS and value is None:
            value = argv[i] if i < len(argv) else ""
            i += 1
        if option == "--account":
            account = value or ""
    return Scan(min(i, len(argv)), account, unknown, unknown_at)


def _option(word: str) -> tuple[str, str | None, str]:
    """One option word: its (last) option, the value it carries itself, and any unknown one."""
    if word.startswith("--"):
        name, has_value, value = word.partition("=")
        wrong = "" if name in VALUE_OPTIONS | FLAGS else name
        return name, value if has_value else None, wrong
    for at, letter in enumerate(word[1:], start=2):
        name = f"-{letter}"
        if name in VALUE_OPTIONS:
            return name, word[at:] or None, ""
        if name not in FLAGS:
            return name, None, name
    return f"-{word[-1]}", None, ""


def name_the_account(argv: list[str]) -> list[str]:
    """`ccs --account NAME account status` is `ccs --account NAME account status NAME`."""
    found = scan(argv)
    words = argv[found.command :]
    if not found.account or words[:1] != ["account"] or not _NAMES_AN_ACCOUNT & set(words[1:2]):
        return argv
    if any(not word.startswith("-") for word in words[2:]):
        return argv
    return [*argv, found.account]


def unknown_option(argv: list[str]) -> str:
    """The error for an option `ccs` does not have before a command; "" when there is none.

    It is never passed on to claude by guessing: the line names the command that does.
    """
    found = scan(argv)
    if not found.unknown:
        return ""
    close = difflib.get_close_matches(found.unknown, sorted(VALUE_OPTIONS | FLAGS), cutoff=0.8)
    possible = f" (Possible options: {', '.join(close)})" if close else ""
    account = ["--account", found.account] if found.account else []
    claude = shlex.join(["ccs", *account, "claude", *argv[found.unknown_at :]])
    return f"No such option: {found.unknown}{possible}. For Claude's own options: {claude}"
