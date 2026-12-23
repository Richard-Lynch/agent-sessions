"""Help text shows bracketed config names such as `[new]` exactly as written, in every command.

Rich reads `[new]` as a markup tag and drops it, so a help string spells it `\\[new]` in the source
(`shell_init._summary` undoes that for the zsh descriptions). Each help field is checked on its own.
"""

import contextlib
import io
import re
import subprocess
import sys

import pytest
import typer
import typer.main
from rich.text import Text
from typer.core import TyperArgument, TyperCommand, TyperGroup, TyperOption
from typer.testing import CliRunner

from agent_sessions.cli import app
from agent_sessions.shell_init import _summary

runner = CliRunner()
Cmd = TyperCommand | TyperGroup
NAME = (
    r"\[[a-z#/@][^\[\]]*\]"  # what Rich reads as a tag: `[new]`, `[accounts.home]`, not `[LABEL]`
)
UNESCAPED = re.compile(rf"(?<!\\){NAME}")


def _walk(command: Cmd, path: list[str]) -> list[tuple[list[str], Cmd]]:
    found = [(path, command)]
    if isinstance(command, TyperGroup):
        for name, sub in command.commands.items():
            if isinstance(sub, TyperCommand | TyperGroup):
                found.extend(_walk(sub, [*path, name]))
    return found


_ROOT = typer.main.get_command(app)
assert isinstance(_ROOT, TyperGroup)
COMMANDS = _walk(_ROOT, [])
COMMANDS_BY_PATH = {" ".join(path): command for path, command in COMMANDS}


def _fields(path: list[str], command: Cmd) -> list[tuple[str, str]]:
    """Every help text of one command, each with a label that says where it is."""
    where = " ".join(["ccs", *path])
    fields = [
        (f"`{where}` help", command.help or ""),
        (f"`{where}` short help", command.short_help or ""),
    ]
    fields.extend(
        (f"`{where}` {param.name} help", param.help)
        for param in command.params
        if isinstance(param, TyperOption | TyperArgument) and param.help
    )
    return [(label, text) for label, text in fields if text]


FIELDS = [field for path, command in COMMANDS for field in _fields(path, command)]


def _rendered(command: Cmd, path: list[str]) -> str:
    ctx = typer.Context(command, info_name=" ".join(["ccs", *path]), terminal_width=200)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        command.format_help(ctx, ctx.make_formatter())
    return " ".join(out.getvalue().split())


@pytest.mark.parametrize(("label", "text"), FIELDS, ids=[label for label, _ in FIELDS])
def test_every_help_field_shows_its_bracketed_names(label: str, text: str) -> None:
    """Rich must show the field as written (backslash escapes aside), name for name."""
    bare = UNESCAPED.findall(text)
    assert not bare, (
        f"{label} has {bare} that Rich reads as markup and drops: write it as `\\{bare[0]}` "
        "in the help string (the backslash is Rich's escape, and does not show)"
    )
    shown = Text.from_markup(text).plain
    assert shown == text.replace("\\[", "[")


def _tags(text: str) -> list[str]:
    return re.findall(NAME, text.replace("\\[", "["))


def _expected_tags(command: Cmd) -> list[str]:
    """Every bracketed name a command's page must show: its help, its parameters', its summaries."""
    texts = [command.help or ""]
    texts += [
        param.help or ""
        for param in command.params
        if isinstance(param, TyperOption | TyperArgument) and not param.hidden
    ]
    if isinstance(command, TyperGroup):
        texts += [
            (sub.short_help or sub.help or "").strip().split("\n\n")[0]
            for sub in command.commands.values()
            if not sub.hidden
        ]
    return [tag for text in texts for tag in _tags(text)]


@pytest.mark.parametrize(
    ("path", "command"), COMMANDS, ids=[" ".join(["ccs", *path]) for path, _ in COMMANDS]
)
def test_every_rendered_help_page_shows_each_name_as_often_as_its_source(
    path: list[str], command: Cmd
) -> None:
    """Counted per name, so one lost occurrence cannot hide behind another."""
    page = _rendered(command, path)
    expected = _expected_tags(command)
    for tag in set(expected):
        assert page.count(tag) == expected.count(tag), (
            f"`ccs {' '.join(path)} --help` shows {tag} {page.count(tag)} times, its help texts "
            f"have it {expected.count(tag)} times: escape it as `\\{tag}` in the help string"
        )


@pytest.mark.parametrize(
    "path", [p for p, c in COMMANDS if isinstance(c, TyperGroup)], ids=" ".join
)
def test_a_group_lists_each_command_summary_with_its_names(path: list[str]) -> None:
    group = COMMANDS_BY_PATH[" ".join(path)]
    assert isinstance(group, TyperGroup)
    page = _rendered(group, path)
    for name, sub in group.commands.items():
        if getattr(sub, "hidden", False):
            continue
        summary = (sub.short_help or sub.help or "").strip().split("\n\n")[0]
        for token in re.findall(NAME, summary.replace("\\[", "[")):
            assert token in page, (
                f"`ccs {' '.join(path)} --help` lost {token} in the summary of {name}"
            )


def test_new_help_shows_the_backend_setting_twice() -> None:
    out = " ".join(runner.invoke(app, ["new", "--help"], terminal_width=200).output.split())
    assert out.count("[new] backend") == 2
    assert "tmux, the default" in out
    assert "\\[" not in out


@pytest.mark.parametrize(
    "path", [[], ["new"], ["account"], ["account", "add"], ["crew"], ["crew", "spawn"], ["mcp"]]
)
def test_help_keeps_its_panels(path: list[str]) -> None:
    out = _rendered(COMMANDS_BY_PATH[" ".join(path)], path)
    assert "╭" in out
    assert "Options" in out or "Commands" in out


def test_typers_own_completion_shows_the_names_without_a_backslash() -> None:
    """The real completion protocol (what the shell's completion function calls)."""
    result = runner.invoke(
        app,
        [],
        env={"_CCS_COMPLETE": "complete_zsh", "_TYPER_COMPLETE_ARGS": "ccs new --"},
        prog_name="ccs",
    )
    assert "Run on this account ([accounts])." in result.output
    assert "(`[new] backend`)" in result.output.replace("\\`", "`")
    assert "\\[" not in result.output


def test_importing_the_cli_loads_no_rich() -> None:
    """Start-up stays light: Rich is loaded only when help is shown."""
    code = (
        "import sys, agent_sessions.cli\n"
        "sys.exit(any(m == 'rich' or m.startswith('rich.') for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


@pytest.mark.parametrize(
    "text", ["on \\[new] x", "a \\\\\\[new] b", "\\\\\\\\\\[accounts.home]", "plain [LABEL]"]
)
def test_the_zsh_summary_reads_a_help_string_the_way_rich_does(text: str) -> None:
    assert _summary(text) == Text.from_markup(text).plain
