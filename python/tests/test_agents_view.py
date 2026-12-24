"""The agents view: Shift+Ctrl+Z or Ctrl+Backslash out of a tmux session opens it (issue #210).

Every other way out lands on the shell; a bg session is never seen leaving by key, so it always
does.
"""

import signal
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, foreground, sessions
from agent_sessions.claude import tmux
from agent_sessions.config import AttachConfig, config_path, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FakeClaude, fixture_json

runner = CliRunner()
ID = "0a0a0a0a"
BUSY = "0b0b0b0b"


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)


@pytest.fixture
def attached(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Each attach the CLI runs as a child, as a tmux client that left by Shift+Ctrl+Z."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_tmux_attach", lambda _argv: True)
    monkeypatch.setattr(
        cli, "_run_attached", lambda argv, _env: calls.append(argv) or tmux.LEAVE_VIEW_STATUS
    )
    return calls


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_exec", calls.append)
    return calls


def fzf_argv(fake_claude: FakeClaude) -> list[str]:
    return (fake_claude.tools.root / "fzf_argv.txt").read_text().splitlines()


def write_config(text: str) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text(text)


def test_a_detach_lands_on_the_view_with_the_session_just_left_selected(
    fake_claude: FakeClaude,
    tty: None,
    attached: list[list[str]],
    execs: list[list[str]],
    ctx: core.Context,
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    child = "00000000-0000-4000-8000-00000000000a"
    parent = "00000000-0000-4000-8000-00000000000d"
    sessions.update(ctx.paths, parent, lambda _: sessions.Record("bg", "/work", "parent"))
    sessions.update(
        ctx.paths,
        child,
        lambda _: sessions.Record(
            "bg",
            "/work",
            "child",
            crew=sessions.Crew(parent, "session", 1, False, "2026-01-01", "task"),
        ),
    )
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    claude = str(fake_claude.bin_dir / "claude")
    assert attached == [[claude, "attach", ID]]
    assert execs == []  # ccs stayed, to show the view
    argv = fzf_argv(fake_claude)
    # It opens in normal mode: one q or esc goes back to the shell.
    assert "--header=enter attach · x stop · ? keys · / search · q shell" in argv
    assert "--prompt=[N] > " in argv
    assert not any(a.startswith("--bind=start:") for a in argv)
    esc = next(a for a in argv if a.startswith("--bind=esc:"))
    assert esc.endswith("change-header(enter attach · x stop · ? keys · / search · q shell)")
    # The parent sorts after the child before crew grouping; the cursor follows displayed order.
    refs = [line.split("\t")[1] for line in fake_claude.tools.fzf_input().splitlines()[1:]]
    assert f"--bind=load:pos({refs.index(ID) + 1})+unbind(load)" in argv


def test_enter_in_the_view_attaches_the_next_session(
    fake_claude: FakeClaude, tty: None, attached: list[list[str]]
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.fzf_picks("", f"busy-one  busy\t{BUSY}\tbusy-one\tscreen")
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    claude = str(fake_claude.bin_dir / "claude")
    # demo, then busy-one from the view, then the view again (esc: fzf has no more answers).
    assert attached == [[claude, "attach", ID], [claude, "attach", BUSY]]


def test_the_view_binds_every_verb(
    fake_claude: FakeClaude, tty: None, attached: list[list[str]]
) -> None:
    del tty, attached
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    argv = fzf_argv(fake_claude)
    bound = {a.removeprefix("--bind=").partition(":")[0] for a in argv if a.startswith("--bind=")}
    assert {"x", "r", "h", "p", "s", "e", "y", "o", "a", "R", "K", "m", "?", "v"} <= bound
    assert any(a.startswith("--bind=f:become(") for a in argv)  # fork, adopt, new end it
    assert any(a.startswith("--bind=esc:transform(") for a in argv)  # esc: the shell
    assert "q:abort" in {a.removeprefix("--bind=") for a in argv}


def test_a_failed_new_in_the_view_is_reported_and_the_view_returns(
    fake_claude: FakeClaude, tty: None, attached: list[list[str]]
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    # n on a session whose folder is not recorded.
    fake_claude.tools.fzf_picks("n", "gone  stop\tdeadbeef\tgone\tcard")
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    assert "error: no session deadbeef" in result.output
    assert len(attached) == 1


def test_a_failed_action_in_the_view_is_reported_and_the_view_returns(
    fake_claude: FakeClaude, tty: None, attached: list[list[str]]
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.fzf_picks("", "gone  stop\tdeadbeef\tgone\tcard")
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    assert "error: " in result.output
    assert len(attached) == 1


def test_a_failing_attach_is_said_and_lands_on_the_shell(
    fake_claude: FakeClaude, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tty
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: 1)
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    assert "`claude attach` exited 1" in result.output
    assert not (fake_claude.tools.root / "fzf_argv.txt").exists()


@pytest.mark.parametrize(
    "status",
    [
        0,  # Claude's detach
        -signal.SIGINT,  # a Ctrl+C that landed while the client was leaving
        128 + signal.SIGINT,
        foreground.SUSPENDED,  # Ctrl+Z in Claude's own agents view
        tmux.LEAVE_VIEW_STATUS,  # a status only a tmux binding makes: not a bg client's
    ],
)
def test_every_way_out_of_a_bg_session_lands_on_the_shell_with_a_hint(
    fake_claude: FakeClaude,
    tty: None,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    del tty
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: status)
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    assert not (fake_claude.tools.root / "fzf_argv.txt").exists()
    if status == tmux.LEAVE_VIEW_STATUS:  # not a way out of a bg client: said, as any other
        assert "exited" in result.output
    else:
        assert "exited" not in result.output
        assert "`ccs` opens the agents view." in result.output


@pytest.mark.parametrize(
    ("status", "view", "said"),
    [
        (tmux.LEAVE_VIEW_STATUS, True, False),  # Shift+Ctrl+Z or Ctrl+\\
        (0, False, False),  # Ctrl+Z, prefix+d, the session closing, tmux's [exited]
        (1, False, True),  # tmux failed
        (-signal.SIGHUP, False, True),  # the client was killed
        (-signal.SIGINT, False, False),
    ],
)
def test_a_tmux_client_lands_on_the_view_only_by_the_leave_key(
    fake_claude: FakeClaude,
    tty: None,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    view: bool,
    said: bool,
) -> None:
    del tty
    monkeypatch.setattr(cli, "_tmux_attach", lambda _argv: True)
    monkeypatch.setattr(cli, "_run_attached", lambda _argv, _env: status)
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(cli.app, ["attach", "demo"])
    assert result.exit_code == 0, result.output
    assert (fake_claude.tools.root / "fzf_argv.txt").exists() is view
    assert ("exited" in result.output) is said
    assert "opens the agents view" not in result.output


def test_view_off_or_no_fzf_means_exec_as_before(
    fake_claude: FakeClaude, tty: None, attached: list[list[str]], execs: list[list[str]]
) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    claude = str(fake_claude.bin_dir / "claude")
    write_config("[attach]\nview = false\n")
    assert runner.invoke(cli.app, ["attach", "demo"]).exit_code == 0
    config_path(Path.home()).unlink()
    fake_claude.tools.remove("fzf")
    assert runner.invoke(cli.app, ["attach", "demo"]).exit_code == 0
    assert execs == [[claude, "attach", ID], [claude, "attach", ID]]
    assert attached == []


def test_run_attached_returns_the_status_and_restores_signals() -> None:
    before = signal.getsignal(signal.SIGINT)
    status = cli._run_attached([sys.executable, "-c", "raise SystemExit(3)"], None)
    assert status == 3
    assert signal.getsignal(signal.SIGINT) == before


def test_attach_section_is_checked() -> None:
    assert parse_config("").attach == AttachConfig(view=True)
    assert parse_config("[attach]\nview = false\n").attach == AttachConfig(view=False)
    with pytest.raises(ConfigError, match="unknown key attach"):
        parse_config("[attach]\nshell = true\n")
