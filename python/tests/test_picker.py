"""The fzf picker: its rows, its own fzf options and `[picker]`, its preview, and picking a
session argument left out on the command line."""

import json
import re
import shlex
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, picker, registry
from agent_sessions.claude import display, view
from agent_sessions.claude.state import Session, State
from agent_sessions.config import PickerConfig, config_path, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FIXTURES, FakeClaude, fixture_json, screen_fixture
from tests.test_core_list import NOW, write_messages
from tests.test_core_new import record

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
    monkeypatch.setattr(
        cli,
        "_run_attached",
        lambda argv, _env: calls.append(argv) or cli.attach_proxy.Outcome(0, cli.Leave.VIEW),
    )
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
    titles = _titles(header)
    assert titles[-2:] == ["UPDATED", "USER"]
    assert not {"STARTED", "AGENT", "ATTACHED"} & set(titles)  # on the card, and in --json
    # UPDATED is the newest of its start (5h), the agent's reply (2m) and the user's (10m).
    assert ANSI.sub("", first.split("\t")[0]).split()[-2:] == ["2m", "10m"]
    assert "\x1b[2m2m\x1b[0m" in first  # dimmed
    widest = max(len(ANSI.sub("", line.split("\t")[0])) for line in picker.lines(listing, now=NOW))
    assert _titles(picker.lines(listing, now=NOW, width=widest)[0])[-1] == "USER"
    # One column short: every NAME and REPO here is under 28 and 22, so USER goes first.
    narrow = picker.lines(listing, now=NOW, width=widest - 1)
    assert _titles(narrow[0])[-1] == "UPDATED"  # USER left out
    assert ANSI.sub("", narrow[1].split("\t")[0]).split()[-1] == "2m"
    assert _titles(picker.lines(listing, now=NOW, width=10)[0])[-1] == "UPDATED"  # never more


LONG_NAME = "agent-sessions-branch-hygiene-and-cleanup"  # 41 characters
LONG_REPO = "a-very-long-repository-name-for-tests"  # 37


def _long_row(fake_claude: FakeClaude, name: str = "agent-sessions-branch-hygien") -> None:
    long = {
        **fixture_json("agents_live.json")[0],
        "name": name,
        "cwd": f"/home/user/{LONG_REPO}",
    }
    fake_claude.agents([long])


def test_name_and_repo_take_the_spare_width(ctx: core.Context, fake_claude: FakeClaude) -> None:
    """With room, NAME and REPO are never cut; without a width, they are cut to 28 and 22."""
    _long_row(fake_claude, LONG_NAME)
    listing = core.list_sessions(ctx, now=NOW)
    drawn = ANSI.sub("", picker.lines(listing, now=NOW, width=200)[1].split("\t")[0])
    assert LONG_NAME in drawn
    assert LONG_REPO in drawn
    unknown = ANSI.sub("", picker.lines(listing, now=NOW)[1].split("\t")[0])
    assert LONG_NAME[: picker.NAME_WIDTH - 1] + "…" in unknown
    assert LONG_REPO[: picker.REPO_WIDTH - 1] + "…" in unknown


def test_repo_and_name_are_cut_before_user_is_dropped(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    _long_row(fake_claude, LONG_NAME)
    listing = core.list_sessions(ctx, now=NOW)
    header, _ = picker.lines(listing, now=NOW, width=500)
    widest = len(ANSI.sub("", header.split("\t")[0]))  # the header is as wide as the table
    cut_repo = picker.lines(listing, now=NOW, width=widest - 10)
    drawn = ANSI.sub("", cut_repo[1].split("\t")[0])
    assert _titles(cut_repo[0])[-1] == "USER"  # every time column kept
    assert len(drawn) <= widest - 10
    # REPO (15 over its 22, NAME 13 over its 28) gives way first, then they share the cut.
    assert LONG_REPO[:30] + "…" in drawn
    assert LONG_NAME[:36] + "…" in drawn
    cut_both = picker.lines(listing, now=NOW, width=widest - 28)
    shown = ANSI.sub("", cut_both[1].split("\t")[0])
    assert (LONG_NAME[:27] + "…", LONG_REPO[:21] + "…") == (shown[:28], shown.split()[3])
    assert _titles(cut_both[0])[-1] == "USER"  # still every time
    # Past 22 and 28, USER goes before REPO, WHERE or NAME are cut any further.
    dropped = picker.lines(listing, now=NOW, width=widest - 30)
    assert _titles(dropped[0])[-1] == "UPDATED"
    assert LONG_NAME[:27] + "…" in ANSI.sub("", dropped[1].split("\t")[0])


@pytest.mark.parametrize(
    ("columns", "listed", "cut"),
    [
        (120, 113, True),  # a side preview would be under 40 columns: it goes below the list
        (200, 130, True),  # about 2/3 list, 1/3 preview
        (300, 197, False),
    ],
)
def test_the_default_layout_at_120_200_and_300_columns(
    ctx: core.Context, fake_claude: FakeClaude, columns: int, listed: int, *, cut: bool
) -> None:
    """The default `[picker]`: the list's width, and long NAME and REPO cut only when it is."""
    _long_row(fake_claude, LONG_NAME + "-" + LONG_NAME)  # 83 characters: NAME gives way first
    listing = core.list_sessions(ctx, now=NOW)
    width = picker.list_width(PickerConfig(), columns)
    assert width == listed
    header, row = picker.lines(listing, now=NOW, width=width)
    drawn = ANSI.sub("", row.split("\t")[0])
    assert len(drawn) <= listed
    assert _titles(header) == ["NAME", "STATE", "REPO", "WHERE", "UPDATED", "USER"]
    assert (LONG_NAME + "-" + LONG_NAME not in drawn) is cut
    assert LONG_REPO in drawn  # the 83-character NAME is the one furthest over: it alone gives way
    full = len(ANSI.sub("", header.split("\t")[0]))  # the header is as wide as the table
    assert full == listed or not cut  # a cut NAME takes every column it can


def test_owner_sized_rows_keep_every_column_at_120_columns(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """The owner's rows: 28-column names and repos; a 120-column terminal, the default layout."""
    _long_row(fake_claude)
    listing = core.list_sessions(ctx, now=NOW)
    width = picker.list_width(PickerConfig(), 120)
    drawn = ANSI.sub("", picker.lines(listing, now=NOW, width=width)[1].split("\t")[0])
    assert "agent-sessions-branch-hygien" in drawn
    assert LONG_REPO in drawn


def _row(
    where: str = "background",
    *,
    live: bool = True,
    rc: str = "ok",
    backend: str = "",  # cc manages it: in sessions.json, with this backend
    attached: tuple[registry.Client, ...] | None = (),
) -> core.Row:
    extra: dict[str, object] = {} if live else {"pid": None, "state": "stopped"}
    session = core.parse_agents(json.dumps([record("t1", **extra)]))[0]
    return core.Row(
        session=session,
        rc=rc,
        where=where,
        managed=bool(backend),
        backend=backend,
        attached=attached,
    )


def _where(row: core.Row) -> str:
    return "".join(text for text, _ in picker.where_pieces(row))


def test_where_reads_where_it_runs_then_where_it_is_open() -> None:
    iterm = registry.Client(1, "iTerm")
    tmux = registry.Client(2, "tmux:cc")
    assert _where(_row()) == "bg"
    assert _where(_row(attached=(iterm,))) == "bg → iterm"
    assert _where(_row(attached=(iterm, tmux))) == "bg → iterm+tmux:cc"
    assert _where(_row(attached=None)) == "bg → ?"  # the clients could not be read
    assert _where(_row("tmux", attached=(iterm,))) == "tmux → iterm"
    assert _where(_row("iTerm (external)")) == "iterm (ext)"
    assert _where(_row("VS Code (external)")) == "vscode (ext)"
    assert _where(_row("Unknown (external)")) == "? (ext)"
    assert _where(_row("—", live=False, backend="tmux")) == "stopped·tmux"
    assert _where(_row(rc="down")) == f"{picker.RC_DOWN} bg"
    assert _where(_row("—", live=False)) == ""  # a transcript cc never managed
    pieces = picker.where_pieces(_row(rc="down", attached=(iterm,)))
    assert pieces == [(f"{picker.RC_DOWN} ", "31"), ("bg", "2"), (" → iterm", "")]
    stopped_unread = _row("—", live=False, backend="tmux", attached=None)
    assert _where(stopped_unread) == "stopped·tmux"  # no `→ ?` on a stopped row
    # A narrow list cuts WHERE from the end: the leading ⊘ survives.
    cut = picker._cut(
        picker._drawn_pieces(picker.where_pieces(_row(rc="down", attached=(iterm,)))), 8
    )
    assert cut[0].startswith(picker.RC_DOWN)


def test_a_cut_cell_keeps_its_colours() -> None:
    """The plain text is cut; each piece left keeps its SGR, and `…` takes the one it ends."""
    iterm = registry.Client(1, "iTerm")
    where = picker._drawn_pieces(picker.where_pieces(_row(rc="down", attached=(iterm,))))
    assert picker._cut(where, 8) == (
        f"{picker.RC_DOWN} bg → …",
        f"\x1b[31m{picker.RC_DOWN} \x1b[0m\x1b[2mbg\x1b[0m → …",
    )
    assert picker._cut(where, 4) == (
        f"{picker.RC_DOWN} b…",
        f"\x1b[31m{picker.RC_DOWN} \x1b[0m\x1b[2mb…\x1b[0m",
    )
    # A crew member's NAME: its indent is plain, the name bold, cut or not.
    assert picker._cut(("  abcdef", "  \x1b[1mabcdef\x1b[0m"), 6) == (
        "  abc…",
        "  \x1b[1mabc…\x1b[0m",
    )
    assert picker._cut(("x stop", "\x1b[2m○ stop\x1b[0m"), 4) == ("x s…", "x s…")  # not its text


def test_the_narrowest_list_cuts_repo_where_and_name_to_6_8_and_10() -> None:
    iterm = registry.Client(1, "iTerm")
    row = _row(rc="down", attached=(iterm,))
    session = replace(row.session, name=LONG_NAME, cwd=f"/home/user/{LONG_REPO}")
    listing = core.Listing(rows=(replace(row, session=session),))
    header, line = picker.lines(listing, now=NOW, width=20)
    assert _titles(header) == ["NAME", "STATE", "REPO", "WHERE", "UPDATED"]  # USER left out
    drawn = line.split("\t")[0]
    name, _, repo, where, _ = re.split(r"\s{2,}", ANSI.sub("", drawn))
    assert name == LONG_NAME[:9] + "…"
    assert repo == LONG_REPO[:5] + "…"
    assert where == f"{picker.RC_DOWN} bg → …"
    # Cut, each keeps its colours: NAME bold, ⊘ red, bg dim.
    assert f"\x1b[1m{LONG_NAME[:9]}…\x1b[0m" in drawn
    assert f"\x1b[31m{picker.RC_DOWN} \x1b[0m\x1b[2mbg\x1b[0m → …" in drawn


def test_the_card_and_the_help_explain_where_in_words() -> None:
    iterm = registry.Client(1, "iTerm")
    card = picker.card(_row(attached=(iterm,), rc="down"))
    assert "         runs as a cc background job; open in iterm" in card
    assert any(line.startswith(f"rc       down ({picker.RC_DOWN})") for line in card)
    stopped = picker.card(_row(where="—", live=False, backend="bg"))
    assert "         stopped: resume starts it in bg" in stopped
    assert "         runs in iTerm, outside cc" in picker.card(_row("iTerm (external)"))
    assert "         runs as a cc background job; no terminal attached" in picker.card(
        _row(backend="bg")
    )
    legend = "\n".join(picker.LEGEND)
    for value in ("bg → iterm", "iterm (ext)", "stopped·bg", picker.RC_DOWN, "UPDATED"):
        assert value in legend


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
    assert "updated  2023-11-15 03:41 (2m)" in card  # the newest of the three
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
    assert picker.card(rows["demo", "background"])[-1] == (
        "enter: attach (Shift+Ctrl+Z or Ctrl+\\ opens view)"
    )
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
    assert f"--preview-window={PickerConfig().preview_window}" in argv
    assert PickerConfig().preview_window.startswith("right,33%,")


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


def test_a_live_screen_is_drawn_without_claude_codes_boilerplate(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.logs(ID, screen_fixture("real_permission").read_bytes().decode())
    card = picker.CARD_SEP.join(["demo", "state    waiting"])
    shown = [ANSI.sub("", line) for line in picker.preview(ctx, ID, card, rows=30, columns=60)]
    assert shown[2] == display.WAITING  # under the title and a blank row
    assert not any("Claude Code v" in line for line in shown)


def test_a_peek_without_its_screen_shows_its_rows(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session("background", ID, "", "demo", "/", 1, "idle", None, None)

    def peek(*_args: object, **_kwargs: object) -> core.Peek:
        return core.Peek(session, ("", "first", "a long row " * 5), "", view.parse_view(["x"]))

    monkeypatch.setattr(core, "peek", peek)
    shown = picker.preview(ctx, ID, "demo", rows=10, columns=20)
    assert shown[2:] == ["first", "a long row a long", "row a long row a", "long row a long row"]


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
