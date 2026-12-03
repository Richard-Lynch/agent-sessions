"""The `ccs` command line: a thin Typer wrapper over the core functions."""

from typing import Annotated

import typer

from agent_sessions import __version__
from agent_sessions.mcp_server import server

app = typer.Typer(
    name="ccs",
    help="Run, list, attach to and supervise Claude Code sessions.",
    no_args_is_help=True,
    add_completion=True,
)


def _print_version(*, value: bool) -> None:
    if value:
        typer.echo(f"ccs {__version__}")
        raise typer.Exit


@app.callback()
def main(
    *,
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


@app.command()
def mcp() -> None:
    """Serve the same operations as MCP tools over stdio."""
    server.run()
