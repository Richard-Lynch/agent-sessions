"""The `ccs` entry point and the MCP server answer with the installed version."""

import asyncio

import pytest
from fastmcp import Client
from typer.testing import CliRunner

import agent_sessions
from agent_sessions.cli import app
from agent_sessions.mcp_server import server

runner = CliRunner()


def test_version_flag_prints_the_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == f"ccs {agent_sessions.__version__}\n"


def test_no_arguments_shows_help() -> None:
    result = runner.invoke(app, [])
    assert "mcp" in result.stdout


def test_mcp_version_tool() -> None:
    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool("version", {})
            return result.data

    assert asyncio.run(call()) == agent_sessions.__version__


def test_mcp_command_runs_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(server, "run", lambda: calls.append("run"))
    result = runner.invoke(app, ["mcp"])
    assert result.exit_code == 0
    assert calls == ["run"]
