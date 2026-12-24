"""The `ccs` command line and the MCP server, over the fake claude and a scratch home."""

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import typer
from fastmcp import Client
from typer.core import TyperGroup
from typer.testing import CliRunner

import agent_sessions
from agent_sessions import cli, core, keepalive
from agent_sessions.cli import app, rewrite_argv
from agent_sessions.config import config_path
from agent_sessions.mcp_server import server
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture

runner = CliRunner()
ID = "0a0a0a0a"
SID = "00000000-0000-4000-8000-00000000000a"
LINK = "https://claude.ai/code/session_0000000000000000"


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record what the CLI would exec instead of replacing the test process."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_exec", calls.append)
    # An attach runs as a child now (the agents view follows a detach): record it the same way.
    monkeypatch.setattr(cli, "_run_attached", lambda argv, _env: calls.append(argv) or 0)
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


@pytest.fixture
def fast_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    original = core.resume_session
    pacing = core.Pacing(rc_wait=0.2, find_wait=0.2, poll=0.01, sleep=lambda _: None)
    monkeypatch.setattr(
        core,
        "resume_session",
        lambda ctx, ref, *, detach, fork=None, trust=False, pacing=pacing, **more: original(
            ctx, ref, detach=detach, fork=fork, trust=trust, pacing=pacing, **more
        ),
    )


@pytest.fixture
def fast_adopt(monkeypatch: pytest.MonkeyPatch) -> None:
    original = core.adopt_session
    pacing = core.Pacing(rc_wait=0.2, find_wait=0.2, poll=0.01, sleep=lambda _: None)
    monkeypatch.setattr(
        core,
        "adopt_session",
        lambda ctx, target, request, *, force=False, trust=False, grace=0.2, pacing=pacing: (
            original(ctx, target, request, force=force, trust=trust, grace=grace, pacing=pacing)
        ),
    )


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


def test_claude_passthrough_without_accounts_drops_a_stale_ccs_account(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCS_ACCOUNT", "stale")
    monkeypatch.setenv("CCS_KEEP", "yes")
    seen: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(cli, "_execve", lambda argv, env: seen.append((argv, env)))
    result = runner.invoke(cli.app, ["claude", "--version"])
    assert result.exit_code == 0, result.output
    argv, env = seen[0]
    assert argv[1:] == ["--version"]
    assert "CCS_ACCOUNT" not in env
    assert env["CCS_KEEP"] == "yes"  # nothing else changes


def test_claude_passthrough_without_accounts_execs_unchanged_when_nothing_is_stale(
    execs: list[list[str]], fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CCS_ACCOUNT", raising=False)
    assert runner.invoke(cli.app, ["claude", "--version"]).exit_code == 0
    assert execs == [[str(fake_claude.bin_dir / "claude"), "--version"]]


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
    assert lines[4] == f"  resume: ccs resume {SID}"
    assert lines[5].startswith("  debug:  ")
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
    assert ["stop", ID] in fake_claude.argvs()


def test_list_plain_and_json(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    plain = runner.invoke(app, ["list", "--plain"])
    assert plain.exit_code == 0, plain.output
    assert plain.output.splitlines()[0].split() == [
        "NAME",
        "STATE",
        "RC",
        "BACKEND",
        "WHERE",
        "ATTACHED",
        "REPO",
        "STARTED",
        "AGENT",
        "USER",
        "UPDATED",
        "ID",
        "LAST",
    ]
    assert plain.output.splitlines()[1].startswith("waiting-one")
    as_json = runner.invoke(app, ["ls", "--json"])
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.output)
    assert data["sources"][core.AGENTS_SOURCE] == "ok"
    assert data["sessions"][0]["name"] == "waiting-one"
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text("[list]\nshow_stopped_days = 100000\n")  # the fixture is old
    everything = runner.invoke(app, ["list", "--all", "--json"])
    assert "sofa" in {s["name"] for s in json.loads(everything.output)["sessions"]}


def test_list_unreadable_is_exit_2_with_the_reason(fake_claude: FakeClaude) -> None:
    fake_claude.set("agents_cmd", rc=3, stderr="no daemon")
    result = runner.invoke(app, ["list"])
    assert result.exit_code != 0
    assert "cannot establish caller identity" in result.output
    assert "no daemon" in result.output
    as_json = runner.invoke(app, ["list", "--json"])
    assert as_json.exit_code != 0
    assert "cannot establish caller identity" in as_json.output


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
    assert [value for value, _ in cli._complete_live(typer.Context(cli._command_tree()), "bu")] == [
        "busy-one"
    ]


def test_exec_replaces_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "execv", lambda exe, argv: seen.append((exe, argv)))
    cli._exec(["/bin/echo", "hi"])
    assert seen == [("/bin/echo", ["/bin/echo", "hi"])]


def test_mcp_version_tool(fake_claude: FakeClaude) -> None:
    fake_claude.agents("[]")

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
    sources = data["sources"]
    assert isinstance(sources, dict)
    assert sources[core.AGENTS_SOURCE] == "ok"
    sessions = data["sessions"]
    assert isinstance(sessions, list)
    first = sessions[0]
    assert isinstance(first, dict)
    assert first["name"] == "waiting-one"
    assert "raw_state" not in first
    assert "status" not in first


def test_mcp_command_runs_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(server, "run", lambda: calls.append("run"))
    result = runner.invoke(app, ["mcp"])
    assert result.exit_code == 0
    assert calls == ["run"]


# --- resume, adopt, doctor, the picker (PR 2) -----------------------------------------------------


def bg_line() -> str:
    return f"backgrounded · {ID} · t1 (idle — send a prompt to start)\n"


def stopped_record(cwd: Path) -> dict[str, object]:
    return {
        **fixture_json("agents_live.json")[0],
        "name": "t1",
        "cwd": str(cwd),
        "state": "stopped",
        "pid": None,
        "status": None,
    }


@pytest.mark.usefixtures("trusted_tmp")
def test_resume_bare_then_attach(
    fake_claude: FakeClaude,
    tmp_path: Path,
    execs: list[list[str]],
    tty: None,
    fast_resume: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del tty, fast_resume
    debug_log = Path.home() / ".local" / "state" / "cc" / "logs" / f"{ID}.debug.log"
    monkeypatch.setenv("CCS_FAKE_RESUME_DEBUG_FILE", str(debug_log))
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=bg_line(), debug_lines=CONNECTED)
    fake_claude.logs(ID, (FIXTURES / "logs_with_link.txt").read_text())
    result = runner.invoke(app, ["r", "t1"])
    assert result.exit_code == 0, result.output
    assert f"RC connected: t1 ({ID})" in result.output
    assert f"  phone:  {LINK}\n" in result.output
    assert f"  attach: ccs attach t1\n  resume: ccs resume {SID}\n" in result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", ID]]
    assert ["--bg", "--resume", SID] in fake_claude.argvs()


@pytest.mark.usefixtures("trusted_tmp", "tty", "fast_resume")
@pytest.mark.parametrize("ref", ["t1", ID, SID])
def test_attach_to_a_stopped_session_offers_to_resume_it(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]], ref: str
) -> None:
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=bg_line(), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = runner.invoke(app, ["attach", ref], input="\n")
    assert result.exit_code == 0, result.output
    assert f"t1 ({SID}) is stopped. Resume it? [Y/n]" in result.output
    assert ["--bg", "--resume", SID] in fake_claude.argvs()
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", ID]]


@pytest.mark.usefixtures("tty")
@pytest.mark.parametrize(("raw", "shown"), [("blocked", "dead"), ("failed", "failed")])
def test_attach_to_an_ended_job_claude_still_lists_offers_to_resume_it(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]], raw: str, shown: str
) -> None:
    # `blocked` with no process: it went away in a restart or a crash.
    dead = {**stopped_record(tmp_path), "state": raw}
    fake_claude.agents([dead])
    fake_claude.agents([dead], include_all=True)
    result = runner.invoke(app, ["attach", "t1"], input="n\n")
    assert result.exit_code == 1, result.output
    assert f"t1 ({SID}) is {shown}. Resume it? [Y/n]" in result.output
    assert execs == []


@pytest.mark.usefixtures("trusted_tmp", "tty", "fast_resume")
def test_attach_to_a_stopped_session_starts_nothing_on_no(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]]
) -> None:
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True)
    result = runner.invoke(app, ["attach", "t1"], input="n\n")
    assert result.exit_code == 1, result.output
    assert f"`ccs resume {SID}` brings it back" in result.output
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())
    assert execs == []


@pytest.mark.usefixtures("tty", "fast_resume")
def test_attach_offering_a_resume_still_refuses_an_untrusted_folder(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]]
) -> None:
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True)
    result = runner.invoke(app, ["attach", "t1"], input="y\n")
    assert result.exit_code == 1, result.output
    assert "isn't a trusted folder" in result.output
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())
    assert execs == []


@pytest.mark.usefixtures("tty")
def test_attach_lists_stopped_sessions_that_share_the_name(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]]
) -> None:
    other = {**stopped_record(tmp_path), "id": "0c0c0c0c", "sessionId": SID[:-1] + "c"}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path), other], include_all=True)
    result = runner.invoke(app, ["attach", "t1"])
    assert result.exit_code == 1, result.output
    assert "names 2 sessions; resume one by id" in result.output
    assert ID in result.output
    assert "0c0c0c0c" in result.output
    assert "Resume it?" not in result.output
    assert execs == []


@pytest.mark.usefixtures("tty")
def test_attach_offers_no_resume_when_live_sessions_share_the_name(
    fake_claude: FakeClaude, tmp_path: Path, execs: list[list[str]]
) -> None:
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    twin = {**live, "id": "0c0c0c0c", "sessionId": SID[:-1] + "c"}
    fake_claude.agents([live, twin])
    fake_claude.agents([live, twin], include_all=True)
    result = runner.invoke(app, ["attach", "t1"])
    assert result.exit_code == 1, result.output
    assert "use the id" in result.output
    assert "Resume it?" not in result.output
    assert execs == []


@pytest.mark.usefixtures("trusted_tmp", "fast_resume")
def test_the_printed_resume_command_picks_its_session_among_namesakes(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    other = {**stopped_record(tmp_path), "id": "0c0c0c0c", "sessionId": SID[:-1] + "c"}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path), other], include_all=True, before_start=True)
    fake_claude.agents([live, other], include_all=True)
    fake_claude.set("bg", stdout=bg_line(), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = runner.invoke(app, ["resume", "-d", SID])  # as the receipt prints it
    assert result.exit_code == 0, result.output
    assert f"  resume: ccs resume {SID}\n" in result.output
    assert ["--bg", "--resume", SID] in fake_claude.argvs()


@pytest.mark.usefixtures("trusted_tmp")
def test_resume_fork_detached(fake_claude: FakeClaude, tmp_path: Path, fast_resume: None) -> None:
    del fast_resume
    live = {**fixture_json("agents_live.json")[0], "name": "copy", "cwd": str(tmp_path)}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=bg_line().replace("t1", "copy"), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = runner.invoke(app, ["resume", "-d", "--fork", "-n", "copy", "--perm", "plan", "t1"])
    assert result.exit_code == 0, result.output
    bg = next(argv for argv in fake_claude.argvs() if argv[0] == "--bg")
    assert "--remote-control=copy" in bg
    assert "copy" in result.output


def test_resume_refuses_an_untrusted_folder(
    fake_claude: FakeClaude, tmp_path: Path, fast_resume: None
) -> None:
    del fast_resume
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True)
    result = runner.invoke(app, ["resume", "-d", "t1"])
    assert result.exit_code == 1, result.output
    assert "isn't a trusted folder" in result.output
    assert not any(argv[0] == "--bg" for argv in fake_claude.argvs())


def test_resume_trust_approves_the_folder(
    fake_claude: FakeClaude, tmp_path: Path, fast_resume: None
) -> None:
    del fast_resume
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    fake_claude.agents([])
    fake_claude.agents([stopped_record(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=bg_line(), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = runner.invoke(app, ["resume", "-d", "--trust", "t1"])
    assert result.exit_code == 0, result.output
    assert f"trusted {tmp_path.resolve()} for Claude Code" in result.output
    assert any(argv[0] == "--bg" for argv in fake_claude.argvs())


def test_resume_needs_a_terminal_unless_detached(fake_claude: FakeClaude) -> None:
    del fake_claude
    result = runner.invoke(app, ["resume", "t1"])
    assert result.exit_code == 2
    assert "attaching needs a terminal" in result.output


def test_resume_unknown(fake_claude: FakeClaude) -> None:
    fake_claude.agents([], include_all=True)
    result = runner.invoke(app, ["resume", "-d", "nothing"])
    assert result.exit_code == 1
    assert "error: no session named 'nothing'" in result.output


@pytest.mark.usefixtures("trusted_tmp")
def test_adopt_asks_then_stops_and_resumes(
    fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_adopt: None
) -> None:
    del fast_adopt
    pid = 2003
    fake_claude.tools.ps_table(
        f"    1     0 /sbin/launchd\n  600     1 someprog\n {pid}   600 claude\n"
    )
    external: dict[str, object] = {
        "kind": "interactive",
        "sessionId": "00000000-0000-4000-8000-000000000201",
        "name": "ext",
        "cwd": str(tmp_path),
        "pid": pid,
        "status": "idle",
        "startedAt": 1,
    }
    fake_claude.agents([external])
    fake_claude.agents([external], include_all=True, before_start=True)
    rec = {
        **fixture_json("agents_live.json")[0],
        "name": "ext",
        "cwd": str(tmp_path),
        "sessionId": "00000000-0000-4000-8000-000000000201",
    }
    fake_claude.agents([rec], include_all=True)
    fake_claude.set("bg", stdout=bg_line().replace("t1", "ext"), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    signalled: list[tuple[int, int]] = []

    def kill(target: int, sig: int) -> None:
        signalled.append((target, sig))
        if sig == core.signal.SIGTERM:  # the fake process exits: `ps` stops listing it
            fake_claude.tools.gone(target)

    monkeypatch.setattr(core.os, "kill", kill)
    declined = runner.invoke(app, ["adopt", "-d", "ext"], input="n\n")
    assert declined.exit_code == 1
    assert "it will be STOPPED" in declined.output
    assert signalled == []
    fake_claude.tools.gone(pid)  # the fake process "exits" on the first check after SIGTERM
    # The first start_time read happens in resolve; mark it gone only after. Re-arm the fake.
    (fake_claude.tools.root / f"gone-{pid}").unlink()
    monkeypatch.setattr(core, "_still_same", lambda p, s: len(signalled) < 2)
    accepted = runner.invoke(app, ["adopt", "-d", "-y", "ext"])
    assert accepted.exit_code == 0, accepted.output
    assert signalled[:2] == [(pid, core.signal.SIGCONT), (pid, core.signal.SIGTERM)]
    assert "Unknown (external)" in accepted.output
    assert f"RC connected: ext ({ID})" in accepted.output
    assert "  resume: ccs resume 00000000-0000-4000-8000-000000000201\n" in accepted.output


def test_adopt_argument_errors(fake_claude: FakeClaude) -> None:
    del fake_claude
    assert runner.invoke(app, ["adopt", "--all-legacy"]).exit_code == 2
    assert runner.invoke(app, ["adopt"]).exit_code == 2
    assert runner.invoke(app, ["adopt", "ext"]).exit_code == 2  # no terminal, not detached


def test_adopt_drain_prints_the_manifest(fake_claude: FakeClaude, tmp_path: Path) -> None:
    fake_claude.agents([])
    manifest = tmp_path / "drain.json"
    result = runner.invoke(app, ["adopt", "--all-legacy", "--manifest", str(manifest)])
    assert result.exit_code == 0, result.output
    assert result.output == f"manifest: {manifest}\n"
    assert json.loads(manifest.read_text()) == []


def test_doctor_exit_status(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 3
    assert "!! unknown status values seen: dreaming" in result.output
    assert result.output.rstrip().endswith("problem(s)")
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    fake_claude.tools.ps_args("")
    clean = runner.invoke(app, ["doctor"])
    assert clean.exit_code == 0, clean.output
    assert clean.output.rstrip().endswith("ok")


def test_picker_attaches_on_enter(
    fake_claude: FakeClaude, execs: list[list[str]], tty: None
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.fzf_picks("", "busy-one  busy\t0b0b0b0b\tbusy-one")
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0, result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", "0b0b0b0b"]]
    header, first = fake_claude.tools.fzf_input().splitlines()[:2]
    assert "NAME" in header
    assert "waiting-one" in first
    assert first.split("\t")[1] == "0c0c0c0c"
    argv = (fake_claude.tools.root / "fzf_argv.txt").read_text().splitlines()
    # fork, adopt and new end the picker; stop runs inside it, then the list reloads.
    assert all(any(a.startswith(f"--bind={k}:become(") for a in argv) for k in ("f", "A", "n"))
    assert any(
        a.startswith("--bind=x:execute(") and " _key stop -- {2} {5})+reload(" in a for a in argv
    )
    preview = next(a for a in argv if a.startswith("--preview="))
    assert " _preview --state " in preview
    assert preview.endswith(" -- {2} {3} {4} {5}")


def test_picker_cancel_does_nothing(
    fake_claude: FakeClaude, execs: list[list[str]], tty: None
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    cancelled = runner.invoke(app, ["list"])
    assert cancelled.exit_code == 0
    assert cancelled.output == ""
    assert execs == []


@pytest.mark.usefixtures("trusted_tmp")
def test_picker_resumes_a_stopped_pick(
    fake_claude: FakeClaude, tmp_path: Path, tty: None, execs: list[list[str]], fast_resume: None
) -> None:
    del tty, fast_resume
    live = {**fixture_json("agents_live.json")[0], "name": "t1", "cwd": str(tmp_path)}
    fake_claude.agents([])
    # The listing (call 1) and the resume's own read (call 2) see it stopped; then it is live.
    fake_claude.agents([stopped_record(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([live], include_all=True)
    fake_claude.set("bg", stdout=bg_line(), debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    fake_claude.tools.fzf_picks("", f"t1  stop\t{ID}\tt1")
    config_path(Path.home()).parent.mkdir(parents=True)
    config_path(Path.home()).write_text("[list]\nshow_stopped_days = 100000\n")
    result = runner.invoke(app, ["list", "--all"])
    assert result.exit_code == 0, result.output
    assert "RC pending: t1" in result.output
    assert execs == [[str(fake_claude.bin_dir / "claude"), "attach", ID]]


def test_picker_is_skipped_without_fzf_or_a_terminal(fake_claude: FakeClaude, tty: None) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.remove("fzf")
    result = runner.invoke(app, ["list"])
    assert result.output.startswith("NAME")
    plain = runner.invoke(app, ["list", "--plain"])
    assert plain.output.startswith("NAME")


def test_picker_reports_unreadable_sources_first(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.tmux_server("hung")
    fake_claude.tools.fzf_picks("", "demo  idle\t0a0a0a0a\tdemo")
    result = runner.invoke(app, ["list"])
    assert result.output.startswith("(tmux:hung) cannot read")
    assert execs[0][-2:] == ["attach", ID]  # then the pick, as usual


# --- peek, send, rename (PR 3) --------------------------------------------------------------------


@pytest.fixture
def fast_send(monkeypatch: pytest.MonkeyPatch) -> None:
    pacing = core.Pacing(poll=0.01, sleep=lambda _: None, attach_wait=5.0, confirm_wait=3.0)
    original_send, original_rename = core.send_message, core.rename_session
    monkeypatch.setattr(
        core,
        "send_message",
        lambda ctx, ref, request, _p=None, expect=None: original_send(
            ctx, ref, request, pacing, expect=expect
        ),
    )
    monkeypatch.setattr(
        core,
        "rename_session",
        lambda ctx, ref, new, _p=None: original_rename(ctx, ref, new, pacing),
    )


def test_peek_plain_raw_and_json(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(
        ID, "\x1b[1mhello\x1b[0m\r\n" + screen_fixture("real_idle").read_bytes().decode()
    )
    plain = runner.invoke(app, ["peek", "demo", "-n", "2"])
    assert plain.exit_code == 0, plain.output
    assert plain.output.splitlines()[-1].strip().startswith("--")  # the status line (vim mode)
    assert len(plain.output.splitlines()) == 2
    raw = runner.invoke(app, ["peek", "demo", "--raw"])
    assert raw.output.startswith("\x1b[1mhello")
    data = json.loads(runner.invoke(app, ["peek", "demo", "--json"]).output)
    assert data["view"]["kind"] == "idle prompt"
    assert data["view"]["input_empty"] is True


def test_peek_colour_is_on_for_a_terminal_and_off_when_piped(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, screen_fixture("real_done").read_bytes().decode())
    coloured = runner.invoke(app, ["peek", "demo", "--color"])
    assert coloured.exit_code == 0, coloured.output
    assert "\x1b[" in coloured.output
    assert "\x1b[" not in runner.invoke(app, ["peek", "demo"]).output  # CliRunner: not a TTY
    assert "\x1b[" not in runner.invoke(app, ["peek", "demo", "--no-color"]).output
    for n in ("0", "3"):  # the same rows with and without colour
        plain = runner.invoke(app, ["peek", "demo", "-n", n]).output.splitlines()
        coloured_rows = runner.invoke(app, ["peek", "demo", "-n", n, "--color"]).output
        assert len(coloured_rows.splitlines()) == len(plain)
    # On a terminal: colour by default, unless NO_COLOR is set.
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert "\x1b[" in runner.invoke(app, ["peek", "demo"]).output
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b[" not in runner.invoke(app, ["peek", "demo"]).output
    assert "\x1b[" in runner.invoke(app, ["peek", "demo", "--color"]).output


def test_peek_unreadable_is_exit_1(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, f"Couldn't read logs for {ID} — connect ENOENT control.sock\n")
    result = runner.invoke(app, ["peek", "demo"])
    assert result.exit_code == 1
    assert "error: `claude logs 0a0a0a0a`: Couldn't read logs" in result.output


def test_send_from_argument_and_stdin(fake_claude: FakeClaude, fast_send: None) -> None:
    del fast_send
    fake_claude.agents([{**fixture_json("agents_live.json")[0]}], call=1)
    fake_claude.agents([{**fixture_json("agents_live.json")[0], "status": "busy"}])
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    result = runner.invoke(app, ["send", "demo", "run the tests", "--as", "ops"])
    assert result.exit_code == 0, result.output
    assert result.output == f"delivered to demo ({ID}): input empty + busy\n"
    assert b"[ops] run the tests" in fake_claude.typed()
    fake_claude.agents([{**fixture_json("agents_live.json")[0]}], call=3)
    piped = runner.invoke(app, ["send", "demo"], input="from a pipe\n")
    assert piped.exit_code == 0, piped.output
    assert b"\x1b[200~from a pipe\x1b[201~" in fake_claude.typed()


def test_send_nothing_is_a_usage_error(fake_claude: FakeClaude) -> None:
    del fake_claude
    result = runner.invoke(app, ["send", "demo"], input="   \n")
    assert result.exit_code == 2
    assert "nothing to send" in result.output


def test_send_refused_and_not_confirmed_exit_codes(
    fake_claude: FakeClaude, fast_send: None
) -> None:
    del fast_send
    fake_claude.agents(fixture_json("agents_live.json"))
    refused = runner.invoke(app, ["send", "shell-one", "x"])
    assert refused.exit_code == 1
    assert "error: not sending to shell-one: it is in shell (!) mode" in refused.output
    fake_claude.screen(ID, "real_idle")  # Enter changes nothing and the status stays idle
    unconfirmed = runner.invoke(app, ["send", "demo", "x"])
    assert unconfirmed.exit_code == 3
    assert unconfirmed.output.startswith("not confirmed: typed into demo")


def test_rename_command(fake_claude: FakeClaude, fast_send: None) -> None:
    del fast_send
    fake_claude.agents([{**fixture_json("agents_live.json")[0]}], call=1)
    fake_claude.agents([{**fixture_json("agents_live.json")[0]}], call=2)
    fake_claude.agents([{**fixture_json("agents_live.json")[0], "name": "widgets-fix"}])
    fake_claude.screen(ID, "real_idle", after="real_done")
    result = runner.invoke(app, ["rename", "demo", "widgets-fix"])
    assert result.exit_code == 0, result.output
    assert result.output == f"renamed demo ({ID}) -> widgets-fix: effect observed\n"
    assert b"/rename widgets-fix" in fake_claude.typed()


def test_mcp_peek_and_send(fake_claude: FakeClaude, fast_send: None) -> None:
    del fast_send
    fake_claude.agents([{**fixture_json("agents_live.json")[0]}], call=1)
    fake_claude.agents([{**fixture_json("agents_live.json")[0], "status": "busy"}])
    fake_claude.logs(ID, screen_fixture("real_idle").read_bytes().decode())
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")

    async def call() -> tuple[dict[str, object], dict[str, object]]:
        async with Client(server) as client:
            peeked = await client.call_tool("peek", {"session": "demo", "lines": 3})
            sent = await client.call_tool("send_message", {"session": "demo", "text": "hi"})
            return peeked.data, sent.data

    peeked, sent = asyncio.run(call())
    assert "raw_state" not in json.dumps([peeked, sent])
    assert peeked["view"]["kind"] == "idle prompt"  # pyrefly: ignore[bad-index] our own dict
    assert sent["confirmed_by"] == "input empty + busy"
    assert sent["id"] == ID


# --- heal, restart, keep, stop --force, supervise (PR 4) ------------------------------------------


def test_stop_force_and_keepalive_refusal(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text('[[keepalive]]\nkey = "k1"\nname = "demo"\npermission = "plan"\n')
    ctx = core.Context.load(home)
    keepalive.bind(
        ctx.paths, "k1", core.resolve("demo", core.read_sessions(ctx, include_all=False))
    )
    refused = runner.invoke(app, ["stop", "demo"])
    assert refused.exit_code == 1
    assert "`cc stop --force` pauses its supervision" in refused.output
    forced = runner.invoke(app, ["stop", "demo", "--force"])
    assert forced.exit_code == 0, forced.output
    assert keepalive.is_paused(ctx.paths, "k1")
    shown = runner.invoke(app, ["keep", "k1"])
    assert shown.output == "k1 (demo): paused, 0a0a0a0a\n"
    assert runner.invoke(app, ["keep", "k1", "on"]).output == "k1 (demo): supervised, 0a0a0a0a\n"
    assert runner.invoke(app, ["keep", "k1", "sideways"]).exit_code == 2


def test_heal_exit_codes(
    fake_claude: FakeClaude, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    ctx = core.Context.load(home)
    ctx.paths.log_dir.mkdir(parents=True)
    now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    ctx.paths.debug_log(ID).write_text(
        f"{now} [DEBUG] [bridge:repl] handleStateChange state=connected\n"
        f"{now} [DEBUG] CCRClient: Heartbeat sent\n"
    )
    fresh = runner.invoke(app, ["heal", "demo"])
    assert fresh.exit_code == 0, fresh.output
    assert fresh.output.startswith("healed demo (0a0a0a0a): none needed")
    ctx.paths.debug_log(ID).unlink()
    monkeypatch.setattr(core, "HEAL_WAIT", 0.2)
    original = core.heal_session
    monkeypatch.setattr(
        core,
        "heal_session",
        lambda ctx, ref, *, force=False, wait=0.2, pacing=None: original(
            ctx, ref, force=force, wait=0.2, pacing=core.Pacing(poll=0.01, sleep=lambda _: None)
        ),
    )
    unverified = runner.invoke(app, ["heal", "demo"])
    assert unverified.exit_code == 3
    assert unverified.output.startswith("not confirmed: respawn done, but no heartbeat")


def test_restart_command(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(app, ["restart", "demo"])
    assert result.exit_code == 0, result.output
    assert result.output == f"respawned demo ({ID})\n"
    busy = runner.invoke(app, ["restart", "busy-one"])
    assert busy.exit_code == 1
    assert "mid-turn" in busy.output


def test_supervise_once_uses_the_configured_tick(fake_claude: FakeClaude, home: Path) -> None:
    fake_claude.agents([])
    fake_claude.agents([], include_all=True)
    config_path(home).parent.mkdir(parents=True)
    config_path(home).write_text("[supervise]\ntick = 7\n")
    result = runner.invoke(app, ["supervise", "--once"])
    assert result.exit_code == 0, result.output
    ctx = core.Context.load(home)
    assert (
        "supervising 0 keepalive entries every 7s"
        in (ctx.paths.log_dir / "supervise.log").read_text()
    )


def test_mcp_install_command(fake_claude: FakeClaude) -> None:
    ccs = fake_claude.bin_dir / "ccs"
    ccs.write_text("#!/bin/sh\n")
    ccs.chmod(0o755)
    result = runner.invoke(app, ["mcp", "install"])
    assert result.exit_code == 0, result.output
    assert result.output == f"added: cc runs {ccs} mcp\n"
    assert fake_claude.argvs()[-1][:5] == ["mcp", "add", "-s", "user", "cc"]
    result = runner.invoke(app, ["mcp", "install"])
    assert result.exit_code == 0, result.output
    assert result.output == f"unchanged: cc runs {ccs} mcp\n"
