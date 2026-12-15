"""The fzf picker: its rows, its own fzf options and `[picker]`, its preview, and picking a
session argument left out on the command line."""

import re
import shlex
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, picker
from agent_sessions.claude import display
from agent_sessions.claude.state import State
from agent_sessions.config import PickerConfig, config_path, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture
from tests.test_core_list import NOW, write_messages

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


def _titles(header: str) -> list[str]:
    return ANSI.sub("", header.split("\t", maxsplit=1)[0]).split()


def test_the_time_columns_and_what_a_narrow_terminal_drops(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    write_messages(ctx, "00000000-0000-4000-8000-00000000000c", "/home/user/widgets", 120, 600)
    listing = core.list_sessions(ctx, now=NOW)
    header, first, *_ = picker.lines(listing, now=NOW)
    assert _titles(header)[-3:] == ["STARTED", "AGENT", "USER"]
    assert ANSI.sub("", first.split("\t")[0]).split()[-3:] == ["5h", "2m", "10m"]
    assert "\x1b[2m2m\x1b[0m" in first  # dimmed, like AGE was
    widest = max(len(ANSI.sub("", line.split("\t")[0])) for line in picker.lines(listing, now=NOW))
    assert _titles(picker.lines(listing, now=NOW, width=widest)[0])[-1] == "USER"
    # One column short: REPO gives it up (`widgets` → `widge…`), and every time stays.
    assert _titles(picker.lines(listing, now=NOW, width=widest - 1)[0])[-1] == "USER"
    cut = widest - 1 - 4  # past what REPO and NAME can give: USER goes, AGENT still fits
    assert _titles(picker.lines(listing, now=NOW, width=cut - 1)[0])[-2:] == ["STARTED", "AGENT"]
    narrow = picker.lines(listing, now=NOW, width=widest - 14)
    assert _titles(narrow[0])[-1] == "STARTED"  # USER, then AGENT, left out
    assert ANSI.sub("", narrow[1].split("\t")[0]).split()[-1] == "5h"
    assert _titles(picker.lines(listing, now=NOW, width=10)[0])[-1] == "STARTED"  # never more


def _long_row(fake_claude: FakeClaude) -> None:
    long = {
        **fixture_json("agents_live.json")[0],
        "name": "agent-sessions-branch-hygien",
        "cwd": "/home/user/a-very-long-repository-name",
    }
    fake_claude.agents([long])


def test_repo_then_name_are_cut_before_a_time_is_dropped(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    _long_row(fake_claude)
    listing = core.list_sessions(ctx, now=NOW)
    header, _ = picker.lines(listing, now=NOW)
    widest = len(ANSI.sub("", header.split("\t")[0]))  # the header is as wide as the table
    cut_repo = picker.lines(listing, now=NOW, width=widest - 10)
    drawn = ANSI.sub("", cut_repo[1].split("\t")[0])
    assert _titles(cut_repo[0])[-1] == "USER"  # every time column kept
    assert len(drawn) <= widest - 10
    assert "a-very-long" in drawn
    assert "a-very-long-repository-name" not in drawn  # REPO was cut, with an ellipsis
    assert "…" in drawn
    assert "agent-sessions-branch-hygien" in drawn  # NAME is cut only after REPO
    cut_name = ANSI.sub("", picker.lines(listing, now=NOW, width=widest - 25)[1].split("\t")[0])
    assert "agent-sessions-branch-hygien" not in cut_name
    assert cut_name.split()[-3:] == ["9h", "-", "-"]  # still every time
    assert _titles(picker.lines(listing, now=NOW, width=widest - 48)[0])[-1] == "STARTED"


def test_owner_sized_rows_keep_every_time_at_200_columns(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """The owner's rows: 28-column names and repos; a 200-column terminal, preview 60% right."""
    _long_row(fake_claude)
    listing = core.list_sessions(ctx, now=NOW)
    width = picker.list_width(PickerConfig(preview_window="right,60%,border-left"), 200)
    header = picker.lines(listing, now=NOW, width=width)[0]
    assert _titles(header)[-3:] == ["STARTED", "AGENT", "USER"]


def test_the_card_gives_the_times_as_local_times(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Kolkata")  # UTC+5:30, no daylight saving
    time.tzset()
    fake_claude.agents(fixture_json("agents_live.json"))
    write_messages(ctx, "00000000-0000-4000-8000-00000000000c", "/home/user/widgets", 120, 600)
    rows = {r.session.ref: r for r in core.list_sessions(ctx, now=NOW).rows}
    widgets = rows["0c0c0c0c"]
    card = picker.card(widgets)
    started = datetime.fromisoformat(widgets.started_at).astimezone().strftime("%Y-%m-%d %H:%M")
    assert f"started  {started} (5h)" in card
    assert "agent    2023-11-15 03:41 (2m)" in card  # NOW is 2023-11-14 22:13:20 UTC
    assert "user     2023-11-15 03:33 (10m)" in card
    other = picker.card(rows["0a0a0a0a"])
    assert "agent    -" in other
    assert "user     -" in other
    monkeypatch.delenv("TZ")
    time.tzset()


def test_the_list_width_leaves_out_a_side_preview_and_the_frame() -> None:
    """The widths fzf 0.74 really gives the list text, measured in a 200-column terminal."""
    assert picker.list_width(PickerConfig(), None) is None
    side = PickerConfig(preview_window="right,60%,border-left")
    assert picker.list_width(side, 200) == 77  # measured; 61 at 160 and 45 at 120
    assert picker.list_width(side, 160) == 61
    assert picker.list_width(side, 120) == 45
    assert picker.list_width(PickerConfig(preview_window="right:60%:border-left"), 200) == 77
    assert picker.list_width(PickerConfig(preview_window="right,60%"), 200) == 76  # measured
    assert picker.list_width(PickerConfig(preview_window="right:60%:noborder"), 200) == 77
    assert picker.list_width(PickerConfig(preview_window="down,40%"), 200) == 193  # measured
    assert picker.list_width(PickerConfig(preview_window="up:40%:wrap"), 200) == 193
    assert picker.list_width(PickerConfig(preview_window="right,60%,hidden"), 200) == 193
    assert picker.list_width(PickerConfig(preview=False), 200) == 193
    assert picker.list_width(PickerConfig(preview_window="left,50"), 200) == 196 - 52 - 2
    assert picker.list_width(PickerConfig(preview_window="left,50,border-right"), 200) == 143
    assert picker.list_width(PickerConfig(preview_window="left,50,noborder"), 200) == 144
    # The alternative layout: taken when the side preview would be narrower than its limit.
    responsive = PickerConfig(preview_window="right,50%,border-left,<100(down,40%)")
    assert picker.list_width(responsive, 300) == 296 - 148 - 2  # a 148-column preview: no switch
    assert picker.list_width(responsive, 160) == 156 - 3  # a 78-column preview: below the list
    smaller = PickerConfig(preview_window="right:60%:<120(right:30%)")
    assert picker.list_width(smaller, 150) == 146 - 44 - 2
    assert picker.list_width(PickerConfig(preview_window="down,<80(right,50%)"), 100) == 93


def test_the_terminal_width_in_a_reload_is_fzfs_plus_its_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FZF_COLUMNS", "196")
    assert picker.terminal_columns() == 200


def test_the_terminal_width_is_fzfs_in_a_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FZF_COLUMNS", "123")
    assert picker.terminal_columns() == 127
    monkeypatch.delenv("FZF_COLUMNS")
    monkeypatch.setattr(picker.os, "get_terminal_size", _no_terminal)
    assert picker.terminal_columns() is None


def _no_terminal(fd: int) -> object:
    msg = f"no terminal on {fd}"
    raise OSError(msg)


def test_long_names_are_cut(ctx: core.Context, fake_claude: FakeClaude) -> None:
    long = {**fixture_json("agents_live.json")[0], "name": "n" * 60}
    fake_claude.agents([long])
    _, row = picker.lines(core.list_sessions(ctx))
    assert "n" * (picker.NAME_WIDTH - 1) + "…" in ANSI.sub("", row)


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


def test_a_live_screen_fits_a_narrow_pane(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, screen_fixture("real_done").read_bytes().decode())
    card = picker.CARD_SEP.join(["a-rather-long-session-name", "state    idle", "where    bg"])
    shown = picker.preview(ctx, ID, card, rows=6, columns=40)
    assert len(shown) <= 6
    assert all(display.width(line) <= 40 for line in shown)


SID = "00000000-0000-4000-8000-0000000000bb"
TAIL = FIXTURES / "transcript_tail.jsonl"


def conversation_card(cwd: str = "/nowhere") -> str:
    return picker.CARD_SEP.join(
        ["demo", "state    stopped", f"folder   {cwd}", "", "enter: resume it, then attach"]
    )


def put_transcript(projects: Path, folder: str = "-some-project") -> None:
    (projects / folder).mkdir(parents=True, exist_ok=True)
    (projects / folder / f"{SID}.jsonl").write_bytes(TAIL.read_bytes())


def test_a_row_without_a_screen_shows_its_conversation(ctx: core.Context) -> None:
    put_transcript(ctx.paths.projects_dir)
    shows = picker.CARD_SEP.join([picker.CONVERSATION, "", SID])
    shown = picker.conversation_preview(ctx, conversation_card(), shows, rows=30, columns=50)
    assert ANSI.sub("", shown[0]) == "demo  stopped"
    assert ANSI.sub("", shown[1]) == "enter: resume it, then attach"
    plain = [ANSI.sub("", line) for line in shown]
    assert f"{display.PROMPT_MARK} and now?" in plain
    assert plain[-1] == "      -removed"
    assert all(display.width(line) <= 50 for line in shown)
    assert len(shown) <= 30


def test_the_preview_command_shows_a_conversation(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    put_transcript(ctx.paths.projects_dir)
    calls = len(fake_claude.argvs())
    shows = picker.CARD_SEP.join([picker.CONVERSATION, "", SID])
    result = runner.invoke(
        cli.app,
        ["_preview", "--", SID, conversation_card(), shows],
        env={"FZF_PREVIEW_COLUMNS": "40", "FZF_PREVIEW_LINES": "12"},
    )
    assert result.exit_code == 0, result.output
    lines = [ANSI.sub("", line) for line in result.output.splitlines()]
    assert lines[0] == "demo  stopped"
    assert lines[-1] == "      -removed"
    assert len(lines) <= 12
    assert len(fake_claude.argvs()) == calls  # no claude call: the transcript is on disk


def test_the_conversation_is_looked_up_in_the_rows_account(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "other-projects"
    put_transcript(other)
    monkeypatch.setattr(picker, "_projects_dir", lambda _ctx, account: other if account else Path())
    shows = picker.CARD_SEP.join([picker.CONVERSATION, "work", SID])
    shown = picker.conversation_preview(ctx, conversation_card(), shows, rows=30, columns=50)
    assert f"{display.PROMPT_MARK} and now?" in [ANSI.sub("", line) for line in shown]


def test_a_removed_account_looks_in_the_default_projects_folder(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(_self: core.Context, name: str) -> None:
        msg = f"no account {name}"
        raise core.CcError(msg)

    monkeypatch.setattr(core.Context, "account", gone)
    put_transcript(ctx.paths.projects_dir)
    shows = picker.CARD_SEP.join([picker.CONVERSATION, "removed", SID])
    shown = picker.conversation_preview(ctx, conversation_card(), shows, rows=30, columns=50)
    assert f"{display.PROMPT_MARK} and now?" in [ANSI.sub("", line) for line in shown]


def test_a_conversation_falls_back_to_the_card(ctx: core.Context) -> None:
    card = conversation_card()
    missing = picker.CARD_SEP.join([picker.CONVERSATION, "", SID])
    expected = picker.card_preview(card, SID, 50)
    assert picker.conversation_preview(ctx, card, missing, rows=30, columns=50) == expected
    put_transcript(ctx.paths.projects_dir)
    odd = picker.CARD_SEP.join([picker.CONVERSATION, "", "../../etc/passwd"])
    assert picker.conversation_preview(ctx, card, odd, rows=30, columns=50) == expected


def test_what_each_row_previews(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    listing = core.list_sessions(ctx)
    by_ref = {row.session.ref: row for row in listing.rows}
    fields = [line.split("\t") for line in picker.lines(listing)[1:]]
    shown = [field[3] for field in fields]
    for field in fields:
        row, shows = by_ref[field[1]], field[3]
        if picker.live_here(row):
            assert shows == picker.SCREEN
        else:  # a live session cc does not run (VS Code, iTerm): its conversation
            assert shows == picker.CARD_SEP.join(
                [picker.CONVERSATION, row.session.account, row.session.session_id]
            )
    assert picker.SCREEN in shown
    stopped = listing.rows[0]
    gone = replace(stopped, session=replace(stopped.session, pid=None, kind="transcript"))
    assert picker.preview_kind(gone).split(picker.CARD_SEP)[0] == picker.CONVERSATION
    anonymous = replace(gone, session=replace(gone.session, session_id=""))
    assert picker.preview_kind(anonymous) == picker.CARD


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
    # Wrapped to the pane fzf reports.
    long_card = f"gone{picker.CARD_SEP}it runs in iterm, outside cc: attach there"
    narrow = runner.invoke(
        cli.app, ["_preview", "--", "x", long_card, "card"], env={"FZF_PREVIEW_COLUMNS": "20"}
    )
    assert narrow.output == "gone\nit runs in iterm,\n  outside cc: attach\n  there\n"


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
    assert "--header=type to search · enter show its screen · esc keys" in argv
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
