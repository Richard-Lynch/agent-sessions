"""The fzf picker: its rows, its own fzf options and `[picker]`, its preview, and picking a
session argument left out on the command line."""

import re
import shlex
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, picker
from agent_sessions.claude.state import State
from agent_sessions.config import PickerConfig, config_path, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture

runner = CliRunner()
ID = "0a0a0a0a"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_has_tty", lambda: True)


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_exec", calls.append)
    # An attach runs as a child now (the agents view follows a detach): record it the same way.
    monkeypatch.setattr(cli, "_run_attached", lambda argv, _env: calls.append(argv) or 0)
    return calls


def fzf_argv(fake_claude: FakeClaude) -> list[str]:
    return (fake_claude.tools.root / "fzf_argv.txt").read_text().splitlines()


def write_config(text: str) -> None:
    config_path(Path.home()).parent.mkdir(parents=True, exist_ok=True)
    config_path(Path.home()).write_text(text)


# --- rows -----------------------------------------------------------------------------------------


def test_where_and_state_are_abbreviated() -> None:
    assert picker.short_where("background") == "bg"
    assert picker.short_where("VS Code (external)") == "vscode"
    assert picker.short_where("—") == ""
    assert picker.short_where("tmux:cc:1.0") == "tmux:cc:1.0"
    assert picker.short_where("background, attached: iTerm") == "bg→iterm"
    assert picker.short_where("background, attached: VS Code + tmux:cc") == "bg→vscode+tmux:cc"
    assert picker.short_where("background, attached: iTerm + tmux:a-long-server") == (
        "bg→iterm+tmux:a-lon…"
    )
    assert ANSI.sub("", picker.short_state(State.STOPPED)) == "○ stop"
    assert ANSI.sub("", picker.short_state(State.WAITING)) == "▲ wait"


def test_rows_are_aligned_under_the_header(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    listing = core.list_sessions(ctx)
    header, *rows = picker.lines(listing, now=0)
    drawn = [ANSI.sub("", line.split("\t")[0]) for line in (header, *rows)]
    # Every row's REPO cell starts under the header's REPO.
    column = drawn[0].index("REPO")
    assert all(line[column - 2 : column] == "  " for line in drawn[1:])
    assert header.split("\t")[1] == ""  # the header carries no ref, so it cannot be picked
    assert rows[0].split("\t")[1] == "0c0c0c0c"  # waiting first


def test_long_names_are_cut(ctx: core.Context, fake_claude: FakeClaude) -> None:
    long = {**fixture_json("agents_live.json")[0], "name": "n" * 60}
    fake_claude.agents([long])
    _, row = picker.lines(core.list_sessions(ctx), now=0)
    assert "n" * (picker.NAME_WIDTH - 1) + "…" in ANSI.sub("", row)


def test_an_attached_background_session_shows_its_clients(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json")[:1])
    table = (FIXTURES / "ps_table.txt").read_text()
    fake_claude.tools.ps_table(f"{table} 3001   301 /opt/homebrew/bin/claude\n")
    fake_claude.tools.ps_args(f"{(FIXTURES / 'ps_args.txt').read_text()} 3001 claude attach {ID}\n")
    listing = core.list_sessions(ctx)
    assert listing.rows[0].as_dict()["where"] == "background, attached: iTerm"
    _, row = picker.lines(listing, now=0)
    assert "\x1b[2mbg→\x1b[0miterm" in row
    assert "where    background, attached: iTerm" in row


def test_card_says_what_enter_does(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    rows = {(r.session.name, r.session.kind): r for r in core.list_sessions(ctx).rows}
    assert picker.card(rows["demo", "background"])[-1] == "enter: attach (Ctrl+Z returns)"
    assert "outside cc: attach there" in picker.card(rows["editor-one", "interactive"])[-1]


# --- fzf's options --------------------------------------------------------------------------------


def test_fzf_runs_with_its_own_options_not_the_shells(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    del tty, execs
    monkeypatch.setenv("FZF_DEFAULT_OPTS", "--height=10% --no-preview")
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    assert (fake_claude.tools.root / "fzf_env.txt").read_text() == "<unset>"
    argv = fzf_argv(fake_claude)
    assert "--height=90%" in argv
    assert "--preview-window=right,60%,border-left" in argv


def test_picker_section_changes_the_look(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    write_config(
        '[picker]\nheight = "100%"\npreview_window = "down,50%"\n'
        "options = \"--border=sharp '--prompt=cc> '\"\n"
    )
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    argv = fzf_argv(fake_claude)
    assert "--height=100%" in argv
    assert "--preview-window=down,50%" in argv
    # `options` come last, so they win over cc's own.
    assert argv[-2:] == ["--border=sharp", "--prompt=cc> "]


def test_picker_preview_can_be_turned_off(
    fake_claude: FakeClaude, tty: None, execs: list[list[str]]
) -> None:
    del tty, execs
    write_config("[picker]\npreview = false\n")
    fake_claude.agents(fixture_json("agents_live.json"))
    runner.invoke(cli.app, ["list"])
    assert not any(a.startswith("--preview") for a in fzf_argv(fake_claude))


def test_picker_section_is_checked() -> None:
    with pytest.raises(ConfigError, match=re.escape("picker.options")):
        parse_config('[picker]\noptions = "\'unclosed"\n')
    with pytest.raises(ConfigError, match=re.escape("unknown key picker.colour")):
        parse_config('[picker]\ncolour = "red"\n')
    assert parse_config("").picker == PickerConfig()


# --- the preview ----------------------------------------------------------------------------------


def test_preview_shows_a_live_sessions_screen(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, screen_fixture("real_idle").read_bytes().decode())
    card = picker.CARD_SEP.join(["demo", "state    idle", "where    background"])
    shown = picker.preview(ctx, ID, card, rows=6)
    assert ANSI.sub("", shown[0]) == "demo  idle · background"
    assert len(shown) <= 6
    assert shown[2].strip()  # blank rows at the top of the screen are dropped


def test_preview_falls_back_to_the_card(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([])
    card = picker.CARD_SEP.join(["gone", "state    stopped"])
    assert picker.preview(ctx, "deadbeef", card, rows=20) == ["gone", "state    stopped"]


def test_preview_command(fake_claude: FakeClaude) -> None:
    fake_claude.agents([])
    result = runner.invoke(cli.app, ["_preview", "deadbeef", f"gone{picker.CARD_SEP}x"])
    assert result.exit_code == 0, result.output
    assert result.output == "gone\nx\n"
    # A row that is not a live background session: its card, without asking claude.
    calls = len(fake_claude.argvs())
    card = runner.invoke(cli.app, ["_preview", "--", "-odd", f"gone{picker.CARD_SEP}y", "card"])
    assert card.output == "gone\ny\n"
    assert len(fake_claude.argvs()) == calls


# --- a session argument left out ------------------------------------------------------------------


def test_a_left_out_session_is_picked(fake_claude: FakeClaude, tty: None) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, screen_fixture("real_idle").read_bytes().decode())
    fake_claude.tools.fzf_picks("", f"demo  idle\t{ID}\tdemo")
    result = runner.invoke(cli.app, ["peek", "-n", "1"])
    assert result.exit_code == 0, result.output
    assert result.output.strip().startswith("--")  # demo's status line
    argv = fzf_argv(fake_claude)
    assert not any(a.startswith("--expect") for a in argv)  # nothing that starts a session
    assert "--header=enter show its screen · ? keys" in argv
    # Only live background sessions are offered.
    refs = [line.split("\t")[1] for line in fake_claude.tools.fzf_input().splitlines()[1:]]
    assert set(refs) == {"0a0a0a0a", "0b0b0b0b", "0c0c0c0c", "0d0d0d0d", "0e0e0e0e"}


def test_resume_picks_among_stopped_sessions(
    fake_claude: FakeClaude, tty: None, tmp_path: Path
) -> None:
    del tty
    stopped = {
        **fixture_json("agents_live.json")[0],
        "name": "t1",
        "cwd": str(tmp_path),
        "state": "stopped",
        "pid": None,
        "status": None,
    }
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents([*fixture_json("agents_live.json")[1:], stopped], include_all=True)
    # No `show_stopped_days` raise: the resume picker offers stopped sessions however old.
    result = runner.invoke(cli.app, ["resume", "-d"])
    assert result.exit_code == 1  # cancelled in fzf
    refs = [line.split("\t")[1] for line in fake_claude.tools.fzf_input().splitlines()[1:]]
    assert refs == [ID]


def test_a_left_out_session_without_a_terminal_is_a_usage_error(fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    result = runner.invoke(cli.app, ["stop"])
    assert result.exit_code == 2
    assert "leaving it out opens a picker" in result.output


def test_nothing_to_pick(fake_claude: FakeClaude, tty: None) -> None:
    del tty
    fake_claude.agents([])
    result = runner.invoke(cli.app, ["heal"])
    assert result.exit_code == 1
    assert "no live session to pick" in result.output


def test_the_0_2_picker_names_still_work(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    listing = core.list_sessions(ctx)
    lines = cli.picker_lines(listing, {"": ""})
    assert [line.split("\t")[1] for line in lines] == [r.session.ref for r in listing.rows]
    fake_claude.tools.fzf_picks("ctrl-x", lines[0])
    picked = cli.run_picker(listing, str(fake_claude.bin_dir / "fzf"), "claude")
    assert picked == ("ctrl-x", listing.rows[0].session.ref)
    assert cli.run_picker(core.Listing(rows=()), "fzf", "claude") is None
    assert cli.picker_lines(core.Listing(rows=())) == []


def test_fzf_failing_is_reported(fake_claude: FakeClaude, tty: None) -> None:
    del tty
    fake_claude.agents(fixture_json("agents_live.json"))
    (fake_claude.tools.root / "fzf_fail.txt").write_text("unknown option: --info=inline-right\n")
    listed = runner.invoke(cli.app, ["list"])
    assert listed.exit_code == 1
    assert "fzf failed (exit 2; cc needs fzf 0.42+): unknown option" in listed.output
    picked = runner.invoke(cli.app, ["stop"])
    assert picked.exit_code == 1
    assert "fzf failed" in picked.output


def test_send_asks_for_the_message_on_a_terminal(
    fake_claude: FakeClaude, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tty
    sent: list[tuple[str, str]] = []

    def send(_ctx: core.Context, ref: str, request: core.SendRequest) -> core.SendResult:
        sent.append((ref, request.text))
        msg = "stop here"
        raise core.CcError(msg)

    monkeypatch.setattr(core, "send_message", send)
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.tools.fzf_picks("", f"demo  idle\t{ID}\tdemo")
    result = runner.invoke(cli.app, ["send"], input="run the tests\n")
    assert "message:" in result.output
    assert sent == [(ID, "run the tests")]


def test_the_card_says_what_enter_does_for_a_command(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    row = core.list_sessions(ctx).rows[0]
    assert picker.card(row, "stop it")[-1] == "enter: stop it"


def test_the_preview_ignores_modules_planted_in_the_folder(tmp_path: Path) -> None:
    planted = tmp_path / "agent_sessions"
    planted.mkdir()
    (planted / "__init__.py").write_text("raise SystemExit('planted module ran')\n")
    (planted / "__main__.py").write_text("raise SystemExit('planted module ran')\n")
    command = [*shlex.split(cli._ccs_command()), "_preview", "--", "x", "card text", "card"]
    done = subprocess.run(
        command, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False
    )
    assert done.stdout == "card text\n", done.stderr
    assert "planted" not in done.stderr
