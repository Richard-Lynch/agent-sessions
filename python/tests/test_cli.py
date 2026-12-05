"""The `ccs` command line and the MCP server, over the fake claude and a scratch home."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
import typer
from fastmcp import Client
from typer.core import TyperGroup
from typer.testing import CliRunner

import agent_sessions
from agent_sessions import cli, core
from agent_sessions.cli import app, rewrite_argv
from agent_sessions.config import config_path
from agent_sessions.mcp_server import server
from tests.conftest import FIXTURES, FakeClaude, fixture_json

runner = CliRunner()
ID = "0a0a0a0a"
LINK = "https://claude.ai/code/session_0000000000000000"


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record what the CLI would exec instead of replacing the test process."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_exec", calls.append)
    return calls


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """`new` through the CLI should not wait seconds for RC evidence."""
    original = core.new_session
    pacing = core.Pacing(rc_wait=0.2, find_wait=0.2, poll=0.01, sleep=lambda _: None)
    monkeypatch.setattr(
        core, "new_session", lambda ctx, request, _p=None: original(ctx, request, pacing)
    )


CONNECTED = ["{ts} [DEBUG] [bridge:repl] handleStateChange state=connected"]


def armed(fake: FakeClaude, work: Path, name: str = "t1") -> None:
    """A fake whose `--bg` starts `name` (visible in `--all` afterwards) and connects RC."""
    fake.set(
        "bg",
        stdout=f"backgrounded · {ID} · t1 (idle — send a prompt to start)\nclaude attach {ID}\n",
        debug_lines=CONNECTED,
    )
    rec = {**fixture_json("agents_live.json")[0], "name": name, "cwd": str(work)}
    fake.agents([])
    fake.agents([rec], include_all=True)
    fake.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())


def test_version_flag_prints_the_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == f"ccs {agent_sessions.__version__}\n"


def test_no_arguments_without_a_terminal_refuses_to_start(fake_claude: FakeClaude) -> None:
    result = runner.invoke(app, [])
    assert result.exit_code == 2
    assert "attaching needs a terminal; pass -d" in result.output
    assert fake_claude.argvs() == []  # nothing started


def test_no_arguments_with_a_terminal_starts_here_and_attaches(
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execs: list[list[str]],
    tty: None,
    fast: None,
) -> None:
    del tty, fast
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    armed(fake_claude, work)
    result = runner.invoke(app, ["-n", "t1"])
    assert result.exit_code == 0, result.output
    assert f"RC connected: t1 ({ID}) in {work.resolve()}" in result.output
    assert f"phone:  {LINK}" in result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", ID]]


def test_new_detached_prints_the_report(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]], fast: None
) -> None:
    del fast
    work = tmp_path / "work"
    work.mkdir()
    armed(fake_claude, work)
    result = runner.invoke(app, ["new", "-d", str(work), "-n", "t1", "--perm", "plan", "--trust"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].startswith("approved ")
    assert lines[1] == f"RC connected: t1 ({ID}) in {work.resolve()}"
    assert lines[2] == f"  phone:  {LINK}"
    assert lines[3] == "  attach: ccs attach t1"
    assert lines[4].startswith("  debug:  ")
    assert execs == []
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert bg[bg.index("--permission-mode") + 1] == "plan"


def test_top_level_detach_and_name_reach_new(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]], fast: None
) -> None:
    del fast
    work = tmp_path / "work"
    work.mkdir()
    armed(fake_claude, work)
    result = runner.invoke(app, ["-d", "-n", "t1", "new", str(work)])
    assert result.exit_code == 0, result.output
    assert execs == []
    assert "--name" in next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")


def test_new_refuses_reserved_passthrough(
    fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    result = runner.invoke(app, ["new", "-d", str(tmp_path), "--", "--resume", "x"])
    assert result.exit_code == 1
    assert "error: --resume is set by cc itself" in result.output
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())


def test_new_keeps_a_raw_flag_with_its_value(
    fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    work = tmp_path / "work"
    work.mkdir()
    armed(fake_claude, work)
    # click fills DIR with `--add-dir` and PROMPT with the value; the split keeps them together.
    result = runner.invoke(app, ["new", "-d", "--", "--add-dir", str(work), "--verbose"])
    assert result.exit_code == 0, result.output
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert bg[-3:] == ["--add-dir", str(work), "--verbose"]
    assert "--" not in bg
    bg_call = fake_claude.bg_call()
    assert bg_call["cwd"] == str(Path.home().resolve())  # the detached default, not the raw value


def test_new_passes_unknown_flags_through_after_the_positionals(
    fake_claude: FakeClaude, tmp_path: Path, fast: None
) -> None:
    del fast
    work = tmp_path / "work"
    work.mkdir()
    armed(fake_claude, work)
    result = runner.invoke(app, ["new", "-d", str(work), "hello", "-n", "t1", "--", "--verbose"])
    assert result.exit_code == 0, result.output
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert bg[-3:] == ["--verbose", "--", "hello"]


def test_perm_and_danger_cannot_be_combined() -> None:
    result = runner.invoke(app, ["new", "-d", "--perm", "plan", "--danger"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output


def test_new_reports_a_refused_directory(fake_claude: FakeClaude, tmp_path: Path) -> None:
    del fake_claude
    result = runner.invoke(app, ["new", "-d", str(tmp_path / "missing")])
    assert result.exit_code == 1
    assert "error: directory does not exist" in result.output


def test_attach_execs_claude_attach(
    fake_claude: FakeClaude, execs: list[list[str]], tty: None
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(app, ["attach", "busy-one"])
    assert result.exit_code == 0, result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", "0b0b0b0b"]]
    assert runner.invoke(app, ["a", "0b0b0b0b"]).exit_code == 0
    assert len(execs) == 2


def test_attach_needs_a_terminal(fake_claude: FakeClaude, execs: list[list[str]]) -> None:
    del fake_claude
    result = runner.invoke(app, ["attach", "busy-one"])
    assert result.exit_code == 2
    assert "attach needs a terminal" in result.output
    assert execs == []


def test_attach_unknown_name(fake_claude: FakeClaude, execs: list[list[str]], tty: None) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(app, ["attach", "nothing"])
    assert result.exit_code == 1
    assert "error: no session named 'nothing'" in result.output
    assert execs == []


def test_stop(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(app, ["stop", "demo"])
    assert result.exit_code == 0, result.output
    assert result.output == f"stopped demo ({ID})\n"
    assert fake_claude.argvs()[-1] == ["stop", ID]


def test_list_plain_and_json(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    plain = runner.invoke(app, ["list", "--plain"])
    assert plain.exit_code == 0, plain.output
    assert plain.output.splitlines()[0].split() == [
        "NAME",
        "STATE",
        "RC",
        "WHERE",
        "REPO",
        "AGE",
        "ID",
    ]
    assert plain.output.splitlines()[1].startswith("waiting-one")
    as_json = runner.invoke(app, ["ls", "--json"])
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.output)
    assert data["sources"] == {core.AGENTS_SOURCE: "ok"}
    assert data["sessions"][0]["name"] == "waiting-one"
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text("[list]\nshow_stopped_days = 100000\n")  # the fixture is old
    everything = runner.invoke(app, ["list", "--all", "--json"])
    assert "sofa" in {s["name"] for s in json.loads(everything.output)["sessions"]}


def test_list_unreadable_is_exit_2_with_the_reason(fake_claude: FakeClaude) -> None:
    fake_claude.set("agents_cmd", rc=3, stderr="no daemon")
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 2
    assert result.output.startswith("(claude agents --json) cannot read:")
    assert "no daemon" in result.output
    as_json = runner.invoke(app, ["list", "--json"])
    assert as_json.exit_code == 2
    assert json.loads(as_json.output)["sessions"] == []


def test_no_claude_on_path_is_exit_2(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del home
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 2
    assert "error: cannot read: no `claude` executable on PATH" in result.output


def test_claude_passthrough_execs_unchanged(
    fake_claude: FakeClaude, execs: list[list[str]]
) -> None:
    result = runner.invoke(app, ["claude", "--version", "--help", "-p", "hi"])
    assert result.exit_code == 0, result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "--version", "--help", "-p", "hi"]]


def test_rewrite_argv() -> None:
    commands = frozenset({"new", "attach", "a", "list", "ls", "stop", "claude", "mcp"})
    assert rewrite_argv(["~/code/x"], commands) == ["new", "~/code/x"]
    assert rewrite_argv(["-d", "~/code/x", "-n", "t1"], commands) == [
        "-d",
        "new",
        "~/code/x",
        "-n",
        "t1",
    ]
    assert rewrite_argv(["-n", "t1", "."], commands) == ["-n", "t1", "new", "."]
    assert rewrite_argv(["list", "--json"], commands) == ["list", "--json"]
    assert rewrite_argv(["bogus"], commands) == ["bogus"]
    assert rewrite_argv(["--version"], commands) == ["--version"]
    assert rewrite_argv([], commands) == []


def test_commands_constant_matches_what_is_registered() -> None:
    group = typer.main.get_command(app)
    assert isinstance(group, TyperGroup)
    assert set(group.commands) == cli.COMMANDS


def test_entry_rewrites_sys_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(cli, "app", seen.append)
    monkeypatch.setattr(sys, "argv", ["ccs", "-d", "~/code/x"])
    cli.entry()
    assert seen == [["-d", "new", "~/code/x"]]


def test_completion_offers_live_names(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    assert cli._complete_session("bu") == ["busy-one"]


def test_exec_replaces_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "execv", lambda exe, argv: seen.append((exe, argv)))
    cli._exec(["/bin/echo", "hi"])
    assert seen == [("/bin/echo", ["/bin/echo", "hi"])]


def test_mcp_version_tool() -> None:
    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool("version", {})
            return result.data

    assert asyncio.run(call()) == agent_sessions.__version__


def test_mcp_list_sessions_tool(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))

    async def call() -> dict[str, object]:
        async with Client(server) as client:
            result = await client.call_tool("list_sessions", {"include_all": False})
            return result.data

    data = asyncio.run(call())
    assert data["sources"] == {core.AGENTS_SOURCE: "ok"}
    sessions = data["sessions"]
    assert isinstance(sessions, list)
    assert sessions[0]["name"] == "waiting-one"


def test_mcp_command_runs_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(server, "run", lambda: calls.append("run"))
    result = runner.invoke(app, ["mcp"])
    assert result.exit_code == 0
    assert calls == ["run"]
