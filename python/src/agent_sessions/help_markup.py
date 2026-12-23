"""Show bracketed names such as `[new]` literally in Rich-rendered `--help`.

Typer renders help through Rich, which reads `[new]` as a markup tag and drops it. The help
strings stay plain (shell completion and the MCP tool descriptions read them as they are), so the
brackets are escaped at the two points where Rich is handed the text (help and Typer's own
completion descriptions), on copies of the command and
its parameters; the boxed, coloured panels are untouched.
"""

import copy

import typer
import typer.rich_utils
from typer.core import TyperArgument, TyperCommand, TyperGroup, TyperOption
from typer.rich_utils import MarkupModeStrict

_ORIGINAL = typer.rich_utils.rich_format_help
_ORIGINAL_TEXT = typer.rich_utils.rich_render_text


def _shown[C: TyperCommand | TyperGroup](command: C) -> C:
    """A copy of `command` whose help texts are safe to give Rich."""
    shown = copy.copy(command)
    shown.help = _escape(command.help)
    shown.short_help = _escape(command.short_help)
    shown.epilog = _escape(command.epilog)
    shown.params = [_shown_param(param) for param in command.params]
    if isinstance(command, TyperGroup) and isinstance(shown, TyperGroup):
        shown.commands = {
            name: _shown(sub) if isinstance(sub, TyperCommand | TyperGroup) else sub
            for name, sub in command.commands.items()
        }
    return shown


def _shown_param[P](param: P) -> P:
    shown = copy.copy(param)
    if isinstance(shown, TyperOption | TyperArgument):
        shown.help = _escape(shown.help)
    return shown


def _escape(text: str | None) -> str | None:
    return typer.rich_utils.escape(text) if text else text


def install() -> None:
    """Route Typer's help rendering through `_shown`."""

    def rich_format_help(
        *, obj: TyperCommand | TyperGroup, ctx: typer.Context, markup_mode: MarkupModeStrict
    ) -> None:
        _ORIGINAL(obj=_shown(obj), ctx=ctx, markup_mode=markup_mode)

    def rich_render_text(text: str) -> str:  # Typer's own completion descriptions
        return _ORIGINAL_TEXT(typer.rich_utils.escape(text))

    typer.rich_utils.rich_format_help = rich_format_help  # pyrefly: ignore[bad-assignment] Typer's vendored click types
    typer.rich_utils.rich_render_text = rich_render_text
