"""The preview pane's drawing: rows wrapped to the pane, cards, and a transcript's conversation."""

from hypothesis import given
from hypothesis import strategies as st

from agent_sessions.claude import display, transcripts
from agent_sessions.claude.transcripts import Turn
from tests.conftest import FIXTURES

CARD_END = "it runs in iterm, outside cc: attach there, or `ccs adopt` it"


def test_cell_width_counts_wide_and_combining_characters() -> None:
    assert display.width("abc") == 3
    assert display.width("漢字") == 4
    assert display.width("é") == 1
    assert display.width("\x1b[1mbold\x1b[0m") == 4


def test_a_long_row_wraps_at_a_word_with_a_hanging_indent() -> None:
    rows = display.wrap("    one two three four five six", 16)
    assert rows == ["    one two", "    three four", "    five six"]
    assert display.wrap("short", 40) == ["short"]


def test_a_row_without_spaces_wraps_at_the_cell() -> None:
    assert display.wrap("abcdefghijkl", 8) == ["abcdefgh", "ijkl"]
    assert display.wrap("ab漢字漢字", 8, words=False) == ["ab漢字漢", "字"]


def test_a_pane_too_narrow_to_wrap_into_crops() -> None:
    assert display.wrap("abcdefgh", 4) == ["abc…"]


@given(st.text(min_size=0, max_size=200), st.integers(min_value=8, max_value=120))
def test_every_wrapped_row_fits(text: str, columns: int) -> None:
    line = text.replace("\n", " ").replace("\r", " ").replace("\x1b", " ")
    for row in display.wrap(line, columns):
        assert display.width(row) <= columns


def test_the_card_wraps_to_the_pane() -> None:
    card = ["demo", "folder   /a/very/long/path/that/goes/on/and/on/forever", "", CARD_END]
    rows = display.wrap_card(card, 30)
    assert all(display.width(row) <= 30 for row in rows)
    assert rows[1] == "folder   /a/very/long/path/tha"
    assert rows[2].startswith("         ")  # a value continues under itself
    # The owner's screenshot: this line ran off the pane, cut mid-word. Prose continues indented.
    assert rows[-3:] == ["it runs in iterm, outside cc:", "  attach there, or `ccs adopt`", "  it"]


def conversation_rows(columns: int, lines: int, *, colour: bool) -> list[str]:
    turns = transcripts.conversation(FIXTURES / "transcript_tail.jsonl")
    return display.conversation(turns, columns=columns, lines=lines, colour=colour)


def test_the_conversation_draws_prompts_replies_and_tool_calls() -> None:
    rows = conversation_rows(60, 100, colour=False)
    assert rows[0] == "❯ check the **repo** status"  # a prompt is shown as it was typed
    assert rows[1] == ""
    assert rows[2:5] == ["⏺ Looking at the repo.", "", "  First the status."]
    assert rows[5] == "  ⎿  Bash(git status)"
    assert "❯ and now?" in rows
    assert "⏺ Done" in rows  # the heading's `##` is dropped
    assert "  All clean." in rows
    assert "      +added" in rows  # a fence's lines are indented, the fence itself is gone
    assert not any("```" in row for row in rows)


def test_the_conversation_is_styled_with_colour() -> None:
    rows = conversation_rows(60, 100, colour=True)
    assert rows[0] == f"{display.BOLD}❯ check the **repo** status{display.RESET}"
    assert f"{display.GREEN}      +added{display.RESET}" in rows
    assert f"{display.RED}      -removed{display.RESET}" in rows
    assert f"  All {display.BOLD}clean{display.RESET}." in rows
    assert f"{display.DIM}  ⎿  Bash(git status){display.RESET}" in rows
    assert not any("\x1b" in row for row in conversation_rows(60, 100, colour=False))


def test_the_conversation_keeps_its_newest_rows_and_fits_the_pane() -> None:
    rows = conversation_rows(24, 6, colour=True)
    assert len(rows) == 6
    assert all(display.width(row) <= 24 for row in rows)
    assert display.strip_ansi(rows[-1]) == "      -removed"


def test_the_cut_marker_fits_a_narrow_pane() -> None:
    turns = [Turn("user", "\n".join(f"l{i}" for i in range(20)))]
    rows = display.conversation(turns, columns=10, lines=20, colour=False)
    assert all(display.width(row) <= 10 for row in rows)


def test_long_prompts_and_older_replies_are_cut() -> None:
    turns = [
        Turn("assistant", ""),  # nothing to draw: no row, no blank row
        Turn("user", "\n".join(f"line {i}" for i in range(10))),
        Turn("assistant", "\n".join(f"old {i}" for i in range(30))),
        Turn("assistant", "\n".join(f"new {i}" for i in range(30))),
    ]
    rows = display.conversation(turns, columns=40, lines=200, colour=False)
    assert rows[:4] == ["❯ line 0", "  line 1", "  line 2", "  … +7 lines"]
    old = [row for row in rows if "old" in row or "+19" in row]
    assert len(old) == 12
    assert old[-1] == "  … +19 lines"
    assert sum("new" in row for row in rows) == 30  # the last reply is whole
