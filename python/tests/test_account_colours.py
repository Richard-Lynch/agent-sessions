"""Account colours (https://github.com/Richard-Lynch/agent-sessions/issues/145).

`[picker.account_colors]` is parsed and checked; each account's ACCOUNT cell in the picker and
`ccs list --plain`, and its card's `account` line, are drawn in its colour.
"""

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, picker
from agent_sessions.config import (
    ACCOUNT_PALETTE,
    PickerConfig,
    colour_sgr,
    parse_config,
)
from agent_sessions.errors import ConfigError
from tests.test_core_new import record

ACCOUNTS = """
[accounts]
[accounts.sub1]
config_dir = ""
[accounts.sub2]
config_dir = "~/.claude-sub2"
[accounts.sub3]
config_dir = "~/.claude-sub3"
"""
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _row(account: str, name: str = "t1") -> core.Row:
    session = core.parse_agents(json.dumps([record(name)]))[0]
    return core.Row(session=replace(session, account=account), rc="ok", where="background")


def _listing(*rows: core.Row) -> core.Listing:
    return core.Listing(rows=rows, sources={"x": "ok"}, multi=True, account_column=True)


# --- config ---------------------------------------------------------------------------------------


def test_colour_names_and_hex_become_sgr() -> None:
    assert colour_sgr("cyan") == "36"
    assert colour_sgr("bright-magenta") == "95"
    assert colour_sgr("#ff8000") == "38;2;255;128;0"
    assert colour_sgr("#FF8000") == "38;2;255;128;0"
    for wrong in ("pink", "Cyan", "#fff", "#gg0000", "bright-", ""):
        assert colour_sgr(wrong) == ""


def test_unset_colours_follow_the_palette_in_account_order() -> None:
    picker_config = parse_config(ACCOUNTS).picker
    assert picker_config.account_colors == (
        ("sub1", ACCOUNT_PALETTE[0]),
        ("sub2", ACCOUNT_PALETTE[1]),
        ("sub3", ACCOUNT_PALETTE[2]),
    )
    assert picker_config.account_sgr() == {"sub1": "36", "sub2": "35", "sub3": "34"}


def test_the_palette_avoids_the_state_colours() -> None:
    state_colours = {"33", "32", "31", "2"}  # busy yellow, idle green, dead red, stopped grey
    assert not {colour_sgr(colour) for colour in ACCOUNT_PALETTE} & state_colours


def test_a_configured_colour_wins_and_the_rest_keep_their_place() -> None:
    text = ACCOUNTS + '[picker.account_colors]\nsub2 = "#00ff00"\nsub3 = "bright-red"\n'
    assert parse_config(text).picker.account_sgr() == {
        "sub1": "36",
        "sub2": "38;2;0;255;0",
        "sub3": "91",
    }


def test_without_accounts_there_are_no_colours() -> None:
    assert parse_config("").picker.account_colors == ()
    assert PickerConfig().account_sgr() == {}


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('sub1 = "pink"', r"picker.account_colors.sub1 = 'pink' is not a colour \(one of: black"),
        ('sub1 = "#abc"', "is not a colour"),
        ("sub1 = 3", "picker.account_colors.sub1 must be str, got int"),
        ('nobody = "red"', "'nobody' is not an account \\(accounts: sub1, sub2, sub3\\)"),
    ],
)
def test_a_wrong_entry_is_a_config_error(table: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(f"{ACCOUNTS}[picker.account_colors]\n{table}\n")


def test_colours_need_accounts() -> None:
    with pytest.raises(ConfigError, match=r"picker.account_colors.sub1 needs \[accounts\]"):
        parse_config('[picker.account_colors]\nsub1 = "red"\n')
    with pytest.raises(ConfigError, match=r"picker\.account_colors must be a table"):
        parse_config(ACCOUNTS + '[picker]\naccount_colors = "red"\n')


# --- the picker -----------------------------------------------------------------------------------


def test_the_account_cell_is_drawn_in_its_colour() -> None:
    colours = {"sub1": "36", "sub2": "38;2;0;255;0"}
    listing = _listing(_row("sub1", "a"), _row("sub2", "b"), _row("sub9", "c"))
    rows = [line.split("\t")[0] for line in picker.lines(listing, colours=colours)[1:]]
    assert "\x1b[36msub1\x1b[0m" in rows[0]
    assert "\x1b[38;2;0;255;0msub2\x1b[0m" in rows[1]
    assert "sub9" in rows[2]
    assert "msub9" not in rows[2]  # an account without a colour is drawn plain
    plain = [ANSI.sub("", line.split("\t")[0]) for line in picker.lines(listing)[1:]]
    assert [ANSI.sub("", row) for row in rows] == plain  # the colour never moves a column


def test_a_cut_account_cell_keeps_its_colour() -> None:
    row = _row("sub1")
    column = next(c for c in core.COLUMNS if c.key == core.ACCOUNT_KEY)
    plain, shown = picker._drawn(row, column, width=None, colours={"sub1": "35"})
    assert (plain, shown) == ("sub1", "\x1b[35msub1\x1b[0m")
    assert picker._cut((plain, shown), 3) == ("su…", "\x1b[35msu…\x1b[0m")


def test_the_card_and_the_title_tint_the_account() -> None:
    lines = picker.card(_row("sub2"))
    field = picker.CARD_SEP.join(lines)
    shown = picker.card_preview(field, "ref", 80, {"sub2": "35"})
    assert "account  \x1b[35msub2\x1b[0m" in shown
    assert [ANSI.sub("", line) for line in shown] == picker.card_preview(field, "ref", 80)
    title = picker._title(lines, 200, {"sub2": "35"})
    assert title.endswith("\x1b[35msub2\x1b[0m")
    assert "\x1b[35m" not in picker._title(lines, 30, {"sub2": "35"})


def test_the_preview_reads_the_colours_from_the_scope(tmp_path: Path) -> None:
    state = tmp_path / "scope.json"
    picker.Scope(account_sgr=(("sub2", "35"),)).save(state)
    assert picker.Scope.load(state).account_sgr == (("sub2", "35"),)
    state.write_text(json.dumps({"account_sgr": [["a", "1"], ["b"], "c", [1, 2]]}))
    assert picker.Scope.load(state).account_sgr == (("a", "1"),)
    picker.Scope(account_sgr=(("sub2", "35"),)).save(state)
    field = picker.CARD_SEP.join(picker.card(_row("sub2")))
    argv = ["_preview", "--state", str(state), "ref", field, "card"]
    shown = CliRunner().invoke(cli.app, argv)  # not a tty: the colours are kept for fzf anyway
    assert shown.exit_code == 0, shown.output
    assert "\x1b[35msub2\x1b[0m" in shown.output


# --- ccs list --plain -----------------------------------------------------------------------------


def test_the_plain_table_tints_the_account_only_when_asked() -> None:
    listing = _listing(_row("sub1", "a"), _row("sub2", "b"))
    plain = core.format_plain(listing)
    assert "\x1b[" not in plain
    tinted = core.format_plain(listing, colours={"sub1": "36"})
    assert "\x1b[36msub1\x1b[0m" in tinted
    assert ANSI.sub("", tinted) == plain


def test_no_color_and_a_pipe_turn_the_table_colour_off(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stdout:
        def __init__(self, *, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    monkeypatch.setattr(cli.sys, "stdout", Stdout(tty=True))
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert cli._colour_out()
    monkeypatch.setenv("NO_COLOR", "1")
    assert not cli._colour_out()
    monkeypatch.setenv("NO_COLOR", "")  # an empty NO_COLOR does not count
    assert cli._colour_out()
    monkeypatch.setattr(cli.sys, "stdout", Stdout(tty=False))
    assert not cli._colour_out()
