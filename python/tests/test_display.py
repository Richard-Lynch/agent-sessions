"""The preview pane's drawing: rows wrapped to the pane, cards, and a transcript's conversation."""

from itertools import pairwise

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_sessions.claude import display, screen, transcripts, view
from agent_sessions.claude.transcripts import Turn
from tests import reflow_corpus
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


def shown_plain(rows: list[str], screen_columns: int, columns: int) -> list[str]:
    return display.pane(screen_of(rows, screen_columns), columns=columns, lines=60, colour=False)


def test_uncoloured_code_after_a_line_at_the_edge_is_not_joined() -> None:
    rows = [
        "⏺ Run it like this:",
        "  print('a call whose line runs right up to the edge of the')",
        "  return result",
        "  import os, sys",
        "─" * 60,
    ]
    shown = shown_plain(rows, 80, 70)
    assert "  print('a call whose line runs right up to the edge of the')" in shown
    assert "  return result" in shown
    assert "  import os, sys" in shown


@pytest.mark.parametrize("pane_columns", [20, 31, 44, 60, 90])
def test_code_tables_lists_and_quotes_are_never_joined_at_any_pane_width(
    pane_columns: int,
) -> None:
    rows = [
        "⏺ Some text that is long enough to run right up to the edge of it",
        "  x = compute(alpha, beta, gamma, delta, epsilon, zeta, eta, th)",
        "  while_loop_body_continues_here",
        "  - a list item that is long enough to run right up to the edge",
        "  continues_like_code_not_text",
        "  > a quote that is long enough to run right up to the edge of it",
        "  > second quoted line",
        "  | a | table row that is long enough to run right up to the edge |",
        "  | b | second row |",
        "─" * 66,
    ]
    shown = shown_plain(rows, 80, pane_columns)
    for needle in ("x = compute(", "while_loop", "continues_like", "> second", "| b |"):
        assert any(row.lstrip().startswith(needle) for row in shown), needle
    assert all(display.width(row) <= pane_columns for row in shown)


def test_a_link_that_did_not_fit_is_joined_to_the_prose_before_it() -> None:
    link = "https://example.invalid/a/very/long/link/that/fills/the/whole/row/of/the/screen"
    rows = [
        "⏺ The files are listed below, in the order they changed in the last run, see",
        f"  {link}",
        "  next line of the reply",
        "─" * 90,
    ]
    shown = shown_plain(rows, 90, 200)
    assert shown[0].endswith(f"see {link}")  # Claude Code wrapped before the link


def test_wide_characters_wrapped_at_the_edge_are_joined_without_a_space() -> None:
    line = "漢" * 29
    rows = [f"⏺ {line}", f"  {line}", "─" * 60]
    shown = shown_plain(rows, 70, 200)
    assert shown[0] == f"⏺ {line}{line}"


@pytest.mark.parametrize("pane_columns", [24, 40, 62, 100])
def test_a_soft_wrapped_reply_is_joined_at_any_pane_width(pane_columns: int) -> None:
    rows = [
        "⏺ The deploy finished and every service answered its health check within a",
        "  few seconds, so the rollout can continue with the next region after the",
        "  usual wait.",
        "─" * 76,
    ]
    shown = shown_plain(rows, 80, pane_columns)
    body = [row for row in shown if not row.startswith("─")]
    joined = " ".join(row.strip() for row in body).replace("⏺ ", "")
    assert joined == " ".join(r.strip() for r in rows[:3]).replace("⏺ ", "")
    assert all(display.width(row) <= pane_columns for row in shown)


def test_hints_are_found_by_their_words_on_a_narrow_screen() -> None:
    # 40 columns: the hint's indent is under 20, so only its words tell it from a reply.
    rows = [
        "⏺ done",
        "",
        " " * 10 + "new task? /clear to save 1k",
        " " * 19 + "◐ medium · /effort",
        "─" * 40,
        "❯ x",
        "─" * 40,
    ]
    shown = shown_plain(rows, 40, 40)
    assert not any("new task?" in row or "/effort" in row for row in shown)


def test_a_reply_line_that_only_resembles_a_hint_is_kept() -> None:
    rows = [
        "⏺ Claude Code shows these hints:",
        "  new task? /clear to save 1k tokens",  # in the reply, not right-aligned
        "      ◐ medium · /effort",  # indented, but ends far from the edge
        "─" * 40,
        "❯ x",
        "─" * 40,
    ]
    shown = shown_plain(rows, 40, 40)
    assert any("new task?" in row for row in shown)
    assert any("/effort" in row for row in shown)


@pytest.mark.parametrize("pane_columns", [30, 50, 100])
def test_a_synthetic_soft_wrapped_reply_is_rejoined_but_its_code_line_is_not(
    pane_columns: int,
) -> None:
    # Not a recording: see the fixtures README.
    shown = pane_of("soft_wrapped_synthetic", pane_columns, 40, colour=False)
    text = " ".join(row.strip() for row in shown)
    assert "within a few seconds, so the next region can start" in text
    assert "metrics moved, and the error budget" in text
    assert "and then exit" in [
        row.strip() for row in shown
    ]  # the code's next line, a row of its own
    assert not any("new task?" in row for row in shown)
    assert all(display.width(row) <= pane_columns for row in shown)


def test_technical_prose_joins_like_before_and_code_stays_apart() -> None:
    # Made-up text at screen widths 80 to 160 (tests/reflow_corpus.py): the rule is judged on
    # the numbers, so one odd row cannot decide it.
    (joined, points), (apart, pairs) = reflow_corpus.join_rates()
    assert points > 60
    assert pairs > 50
    assert joined >= points * 0.95
    assert apart >= pairs * 0.9


@pytest.mark.parametrize("columns", reflow_corpus.WIDTHS)
def test_no_prose_is_joined_to_a_different_paragraph_or_loses_a_word(columns: int) -> None:
    for text in reflow_corpus.PARAGRAPHS:
        rows = reflow_corpus.paragraph_rows(text, columns)
        shown = reflow_corpus.shown_rows([*rows, "", "  Another paragraph follows."], columns)
        assert " ".join(row.strip() for row in shown if row).replace("⏺ ", "") == (
            text + " Another paragraph follows."
        )


@pytest.mark.parametrize(
    "row",
    [
        "the first half is fine; the second half needs another look before merge",
        "The file(s) below changed and the test(s) for them were run again today",
        "see the notes (above) and the list [1] of open items for the details",
        "which costs about $5 a month, and is still well within the budget we set",
        "the retry loop calls fetch_all() twice and then gives up after a short wait",
        "I set timeout = 30 in the config and the suite still took twelve minutes",
        "return values are checked at the call site, and errors are reported once",
        "print statements were removed from the hot path in all of the 14 places",
        "class names follow the module they live in, as listed in the notes below:",
        "https://example.invalid/search?x=1 was opened and nothing in it had moved",
    ],
)
def test_a_technical_sentence_is_not_a_code_row(row: str) -> None:
    assert not display._is_code_row(row)


@pytest.mark.parametrize(
    "row",
    [
        "x = compute(alpha, beta, gamma, delta, epsilon, zeta, eta, theta)",
        "print('a call whose line runs right up to the edge of the screen')",
        "if (total > limit) {",
        "git push origin main --force-with-lease --follow-tags --atomic",
        "return a + b + c",
        "import os",
        'fmt.Println("hello")',
    ],
)
def test_a_statement_is_a_code_row(row: str) -> None:
    assert display._is_code_row(row)


@pytest.mark.parametrize("columns", reflow_corpus.WIDTHS)
def test_code_among_prose_is_never_joined_wrongly(columns: int) -> None:
    for name, items in reflow_corpus.MIXED_BLOCKS.items():
        _points, _joined, wrong = reflow_corpus.mixed_result(items, columns)
        assert not wrong, name


def test_korean_words_keep_their_space_where_a_row_was_wrapped() -> None:
    first = "서비스는 업데이트 후에 저절로 다시 시작되지만 설정은"
    rows = [f"⏺ {first}", "  다시 읽지 않으므로 바뀐 시간 제한은 다음 전체 실행부터", "─" * 56]
    shown = shown_plain(rows, 56, 200)
    assert shown[0].startswith(f"⏺ {first} 다시 읽지")


@pytest.mark.parametrize(
    "row",
    [
        "To see what the tool would do, pass --dry-run and --verbose together; it then",
        "usage > 80% the pool moves on, and if a < b the earlier reset wins. So x -> y",
        "Then run make check --fix --all once more and keep the open items in mind",
    ],
)
def test_a_sentence_naming_flags_or_operators_is_not_a_code_row(row: str) -> None:
    assert not display._is_code_row(row)


def test_a_code_row_does_not_make_the_sentences_next_to_it_code() -> None:
    texts = [
        "  Before the release, run the checks once more and keep the open items in mind",
        "  make check --fix --all",
        "  After that the release can go out, and keep the open items in mind as well",
    ]
    assert display._code_rows(texts) == [False, True, False]


def test_a_sentence_naming_a_call_with_arguments_is_not_a_code_row() -> None:
    assert not display._is_code_row(
        "The loader calls fetch_all(client, urls) first, then parse(text, strict=True) on"
    )
    assert display._is_code_row("    result = fetch_all(client,")
