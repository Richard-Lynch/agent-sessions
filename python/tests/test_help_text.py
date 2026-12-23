"""Help text shows bracketed config names such as `[new]` exactly as written, in every command."""

import contextlib
import io
import re

import pytest
import typer.main
import typer.rich_utils
from typer.core import TyperCommand, TyperGroup
from typer.testing import CliRunner

from agent_sessions.cli import app

runner = CliRunner()

Cmd = TyperCommand | TyperGroup
BRACKETED = re.compile(r"\[[A-Za-z_][\w -]*\]")


def _walk(command: Cmd, path: list[str]) -> list[tuple[list[str], Cmd]]:
    found = [(path, command)]
    if isinstance(command, TyperGroup):
        for name, sub in command.commands.items():
            if isinstance(sub, TyperCommand | TyperGroup):
                found.extend(_walk(sub, [*path, name]))
    return found


def _source_help(command: Cmd) -> str:
    texts = [command.help or "", command.short_help or ""]
    texts += [getattr(p, "help", None) or "" for p in command.params]
    return "\n".join(texts)


_ROOT = typer.main.get_command(app)
assert isinstance(_ROOT, TyperGroup)
COMMANDS = _walk(_ROOT, [])
COMMANDS_BY_PATH = [(" ".join(p), c) for p, c in COMMANDS]


def _rendered(command: Cmd, path: list[str]) -> str:
    ctx = typer.Context(command, info_name=" ".join(["ccs", *path]), terminal_width=200)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        command.format_help(ctx, ctx.make_formatter())
    return out.getvalue()


@pytest.mark.parametrize(
    ("path", "command"), COMMANDS, ids=lambda v: " ".join(v) if isinstance(v, list) else ""
)
def test_help_keeps_bracketed_names(path: list[str], command: Cmd) -> None:
    # Rendered from the command itself: `ccs claude --help` goes through to claude by design.
    out = _rendered(command, path)
    flat = " ".join(out.split())
    for token in set(BRACKETED.findall(_source_help(command))):
        assert token in flat, f"`ccs {' '.join(path)} --help` lost {token}"
    assert "\\[" not in out


def test_new_help_shows_the_backend_setting_twice() -> None:
    out = " ".join(runner.invoke(app, ["new", "--help"], terminal_width=200).output.split())
    assert out.count("[new] backend") == 2
    assert "tmux, the default" in out


@pytest.mark.parametrize(
    "path", [[], ["new"], ["account"], ["account", "add"], ["crew"], ["crew", "spawn"], ["mcp"]]
)
def test_help_keeps_its_panels(path: list[str]) -> None:
    command = dict(COMMANDS_BY_PATH)[" ".join(path)]
    out = _rendered(command, path)
    assert "╭" in out
    assert "Options" in out or "Commands" in out


def test_completion_descriptions_keep_brackets_without_a_backslash() -> None:
    text = typer.rich_utils.rich_render_text("Run on this account ([accounts]).")
    assert text == "Run on this account ([accounts])."


def test_the_help_strings_themselves_are_unescaped() -> None:
    """Shell completion and other readers see the plain text, so no backslash is added to it."""
    assert all("\\[" not in _source_help(command) for _, command in COMMANDS)
