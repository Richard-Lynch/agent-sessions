"""The preview pane's drawing: rows wrapped to the pane, cards, and a transcript's conversation."""

from itertools import pairwise

from hypothesis import given
from hypothesis import strategies as st

from agent_sessions.claude import display, screen, transcripts, view
from agent_sessions.claude.transcripts import Turn
from tests.conftest import FIXTURES, screen_fixture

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


# --- a live screen in the pane --------------------------------------------------------------------


def pane_of(name: str, columns: int, lines: int, *, colour: bool = True) -> list[str]:
    rendered = screen.render_logs(screen_fixture(name).read_bytes())
    return display.pane(rendered, columns=columns, lines=lines, colour=colour)


def test_a_waiting_permission_prompt_is_pinned_on_top_in_red() -> None:
    rows = pane_of("real_permission", 60, 30)
    assert rows[0] == f"\x1b[0;1;31m{display.WAITING}\x1b[0m"
    plain = [display.strip_ansi(row) for row in rows]
    asked = next(i for i, row in enumerate(plain) if "Do you want to create hello.txt?" in row)
    assert asked < 10
    assert "\x1b[0;1;31m" in rows[asked]
    assert len(rows) <= 30
    assert all(display.width(row) <= 60 for row in rows)


def test_a_done_screen_drops_the_chrome_and_fits_the_pane() -> None:
    rows = pane_of("real_done", 72, 30)
    plain = [display.strip_ansi(row) for row in rows]
    assert all(display.width(row) <= 72 for row in rows)
    assert not any("▐▛" in row or "Claude Code v" in row for row in plain)  # the banner
    assert not any(row.startswith("⚠") for row in plain)  # the notice
    assert not any("/effort" in row for row in plain)  # the hint
    assert f"{view.PROMPT_MARK}" not in [row.strip() for row in plain]  # the empty input box
    assert plain[-1].strip().startswith("-- INSERT --")  # the status line, kept
    assert rows[-1].startswith("\x1b[0;2m")  # and dimmed
    assert any(row.startswith("⏺ Write(") for row in plain)
    assert not any(a == b == "" for a, b in pairwise(plain))


def test_typed_input_keeps_its_box() -> None:
    plain = pane_of("real_typed", 60, 30, colour=False)
    assert any("Use the Write tool" in row for row in plain)
    assert plain.count("─" * 60) == 2  # its rules, redrawn at the pane's width


def test_long_tool_output_is_folded() -> None:
    lines = [f"\x1b[{i + 2};1H      line {i}".encode() for i in range(20)]
    head = "\x1b[1;1H⏺ Bash(seq 20)\x1b[2;1H  ⎿  first".encode()
    data = head + b"".join(lines[1:])
    rows = display.pane(
        screen.render(data, columns=60, lines=30), columns=60, lines=30, colour=False
    )
    assert rows[0] == "⏺ Bash(seq 20)"
    assert rows[1:6] == [
        "  ⎿  first",
        "      line 1",
        "      line 2",
        "      line 3",
        "      line 4",
    ]
    assert rows[6] == "      … +15 lines"


def test_the_pane_without_colour_and_in_a_few_rows() -> None:
    rows = pane_of("real_done", 40, 5, colour=False)
    assert len(rows) == 5
    assert not any("\x1b" in row for row in rows)
    assert display.pane(screen.render(b"x"), columns=40, lines=0) == []


def screen_of(rows: list[str], columns: int = 60) -> screen.Screen:
    return screen.render("\r\n".join(rows).encode(), columns=columns, lines=len(rows) + 1)


def test_prose_claude_code_wrapped_is_rejoined_then_wrapped_at_the_pane() -> None:
    rule = "─" * 40
    rows = [
        "⏺ The first reply row runs right up to the edge of",
        "  the screen and continues here.",
        "  - a list item that also runs right up to the edge",
        "    and continues under its text.",
        "  - a second item, short.",
        "                    new task? /clear to save 1k",
        rule,
        "❯ typed",
        rule,
    ]
    shown = display.pane(screen_of(rows), columns=30, lines=40, colour=False)
    assert shown[:3] == [
        "⏺ The first reply row runs",
        "  right up to the edge of the",
        "  screen and continues here.",
    ]
    assert "    continues under its text." in shown  # a list item continues under its text
    assert "  - a second item, short." in shown  # a new item is not joined to the one above
    assert not any("new task?" in row for row in shown)  # a right-aligned hint
    assert all(display.width(row) <= 30 for row in shown)


@given(st.text(alphabet="ab 漢⏺❯-─x", max_size=150), st.integers(min_value=8, max_value=50))
def test_every_pane_row_fits(text: str, columns: int) -> None:
    rows = display.pane(screen_of([text], 200), columns=columns, lines=50, colour=True)
    assert all(display.width(row) <= columns for row in rows)


def test_code_tables_and_short_lines_are_not_joined() -> None:
    rows = [
        "⏺ Here is the code and a table, all of it laid out on wide rows:",
        "  \x1b[33mdef\x1b[0m f(a, b, c):",  # highlighted code: starts in another colour
        "  return a + b + c",
        "  x = 1",  # would have fitted on the row above: not a soft wrap
        "  ┌──────────┬──────────┐",
        "  │ column one with a long cell that reaches the edge     │",
        "  │ two      │",
        "  └──────────┴──────────┘",
        "─" * 66,
    ]
    shown = display.pane(screen_of(rows, 80), columns=60, lines=40, colour=False)
    assert "  def f(a, b, c):" in shown
    assert "  return a + b + c" in shown
    assert "  x = 1" in shown
    assert "  │ two      │" in shown
    assert shown[-1] == "─" * 60  # a lone rule is redrawn, not wrapped


def test_a_right_aligned_row_inside_a_reply_is_kept() -> None:
    rows = [
        "⏺ A reply with a far-indented line:",
        "            indented code that runs right up to the edge",
        "",
        " " * 23 + "new task? /clear to save 1k tokens",  # ends 2 short of the edge
        "─" * 59,
        "❯ x",
        "─" * 59,
    ]
    shown = display.pane(screen_of(rows), columns=60, lines=40, colour=False)
    assert any("indented code" in row for row in shown)
    assert not any("new task?" in row for row in shown)


def test_a_permission_prompt_taller_than_the_pane_keeps_its_question() -> None:
    rows = pane_of("real_permission", 60, 6, colour=False)
    assert rows[0] == display.WAITING
    assert rows[1].strip() == "Do you want to create hello.txt?"
    assert len(rows) == 6
