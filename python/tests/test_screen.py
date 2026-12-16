"""Rendering escape-laden output into rows, with the faint cells remembered."""

import pytest

from agent_sessions.claude import screen, view
from tests.conftest import screen_fixture


def test_render_applies_escapes_and_trims() -> None:
    data = b"first\r\nsecond\x1b[31m red\x1b[0m   \r\n\r\n\r\n"
    assert screen.render(data, columns=20, lines=5).rows() == ["first", "second red"]


def test_clear_and_home_replace_the_screen() -> None:
    s = screen.Screen(columns=10, lines=3)
    s.feed(b"old text\r\nmore")
    s.feed(b"\x1b[2J\x1b[Hnew")
    assert s.rows() == ["new"]
    assert s.text() == "new"


@pytest.mark.parametrize(
    "sequence",
    [
        b"\x1b[?6n",  # a private status query
        b"\x1b[6n",
        b"\x1b[?996n",
        b"\x1b[?4m",  # a private marker on a handler that takes none
        b"\x1b[?2A",
        b"\x1b[1;2;3A",  # more parameters than the handler takes
        b"\x1b[9K",  # an erase mode that does not exist
        "\x1b[\u00b2A".encode(),  # a digit that is not a number
    ],
)
def test_a_sequence_pyte_cannot_handle_is_skipped(sequence: bytes) -> None:
    s = screen.Screen(columns=20, lines=3)
    s.feed(b"before " + sequence)
    s.feed(b"\r\n\x1b[2mdim\x1b[22m after")
    assert s.rows()[0].startswith("before")
    assert s.rows()[1] == "dim after"
    assert s.faint()[1] == frozenset({0, 1, 2})


def test_a_skipped_sequence_split_across_reads_leaves_the_text_alone() -> None:
    s = screen.Screen(columns=20, lines=3)
    for chunk in (b"he\x1b[", b"?6", b"nllo"):
        s.feed(chunk)
    assert s.rows() == ["hello"]


def test_a_handler_that_fails_after_moving_the_cursor_keeps_it_on_screen() -> None:
    """Text drawn off the screen would leave a stale empty prompt for the send gate."""
    s = screen.Screen(columns=20, lines=3)
    s.feed("\x1b[3;1H\u276f ".encode() + b"\x1b[?6h\x1b[9999ddraft")
    assert s.rows()[2] == "draft"  # origin mode moved the cursor to column 1


def test_a_sequence_that_fails_midway_is_skipped_to_its_end() -> None:
    for end in (b";1Htail", b";1\x1b[1Gtail"):  # ended by its final byte, or by a new sequence
        whole = screen.Screen(columns=20, lines=3)
        whole.feed(b"\x1b[" + b"1" * 5000 + end)
        split = screen.Screen(columns=20, lines=3)
        for byte in b"\x1b[" + b"1" * 5000 + end:
            split.feed(bytes([byte]))
        assert whole.rows() == split.rows() == ["tail"]


def test_a_skipped_sequence_keeps_a_pending_wrap() -> None:
    assert screen.render(b"abcd\x1b[?6ne", columns=4, lines=3).rows() == ["abcd", "e"]


def test_an_escape_that_ends_a_bad_sequence_starts_the_next() -> None:
    data = b"keep\x1b[" + b"1" * 5000 + b"\x1b[2J\x1b[Htail"
    assert screen.render(data, columns=20, lines=3).rows() == ["tail"]


BOX = "─" * 30


@pytest.mark.parametrize(
    ("drawn", "text"),
    [
        ("\u276f \x1b[2mab\x1b[22m\r\x1b[2C界", "界"),  # wide, over a faint suggestion
        ("\x1b[2mold\x1bc{box}\r\n\u276f draft", "draft"),  # a full reset ends faint too
        ("\u276f \x1b[2m界界\x1b[22mab", "ab"),  # columns and text positions differ
        ("\u276f \x1b[2m界界 suggestion\x1b[22m", ""),
        ("\u276f \x1b[2m界\x1b[22mX\r\x1b[2C\x1b[2P", "X"),  # the suggestion deleted
        ("\u276f X\r\x1b[2C\x1b[2m\x1b[2@ab\x1b[22m", "X"),  # one inserted before the draft
        ("\x1b7\x1b[2m\x1b8\u276f draft", "draft"),  # a restored cursor is not faint
    ],
)
def test_a_draft_is_never_taken_for_a_suggestion(drawn: str, text: str) -> None:
    data = f"{BOX}\r\n{drawn.replace('{box}', BOX)}\r\n{BOX}".encode()
    s = screen.render(data, columns=40, lines=6)
    parsed = view.parse_view(s.rows(), s.faint())
    assert parsed.recognised
    assert (parsed.input_text, parsed.input_empty) == (text, text == "")


def test_half_overwritten_wide_characters_still_render() -> None:
    assert screen.render("界\rX".encode()).rows() == ["X"]
    assert screen.render("界b\rX".encode()).rows() == ["X b"]
    accented = styled("界b\r\x1b[C\u0301".encode())  # drawn from the second half: still whole
    assert [(c.text, c.width) for c in accented] == [("界\u0301", 2), ("b", 1)]
    assert screen.render("界b\r\x1b[X".encode()).rows() == ["  b"]


def styled(data: bytes) -> tuple[screen.Cell, ...]:
    return screen.render(data, columns=40, lines=3).styled_rows()[0]


def test_cells_keep_pytes_colours_and_attributes() -> None:
    first = styled(b"\x1b[1;38;5;174mX")[0]
    assert first.style == screen.Style(fg="d78787", bold=True)
    assert "38;5;174" in screen.ansi([first])
    assert "38;2;1;2;3" in screen.ansi(styled(b"\x1b[38;2;1;2;3mY"))
    red, bright, blue = styled(b"\x1b[31mr\x1b[91mb\x1b[0;44mz")
    assert (red.style.fg, bright.style.fg, blue.style.bg) == ("red", "brightred", "blue")
    assert screen.ansi([red, bright, blue]) == "\x1b[0;31mr\x1b[0;91mb\x1b[0;44mz\x1b[0m"
    attrs = styled(b"\x1b[3;4;9;7mi")[0].style
    assert (attrs.italics, attrs.underscore, attrs.strikethrough, attrs.reverse) == (True,) * 4
    assert screen.ansi(styled(b"\x1b[3;4;9;7mi")) == "\x1b[0;3;4;7;9mi\x1b[0m"


def test_faint_cells_come_out_faint_and_rows_end_reset() -> None:
    row = styled(b"\x1b[2mdim\x1b[22m plain")
    assert row[0].style.faint
    assert not row[-1].style.faint
    assert screen.ansi(row).startswith("\x1b[0;2mdim\x1b[0m plain")
    assert screen.ansi(styled(b"\x1b[1mbold")).endswith("\x1b[0m")
    assert screen.ansi(styled(b"plain")) == "plain"


def test_a_wide_character_is_one_cell_of_width_two() -> None:
    row = styled("漢x".encode())
    assert [(c.text, c.width) for c in row] == [("漢", 2), ("x", 1)]


def test_an_odd_colour_name_is_left_out() -> None:
    assert screen.Style(fg="zzzzzz").sgr() == ""
    assert screen.Style(fg="nonsense").sgr() == ""


def test_styled_rows_read_as_the_plain_rows_on_every_fixture() -> None:
    for name in REAL:
        for rendered in (screen.render_logs(data(name)), screen.render(data(name))):
            assert [screen.plain(row) for row in rendered.styled_rows()] == rendered.rows()


REAL = (
    "real_done",
    "real_idle",
    "real_midturn",
    "real_midturn_bash",
    "real_permission",
    "real_permission_moved",
    "real_shell",
    "real_suggestion",
    "real_typed",
)


def data(name: str) -> bytes:
    return screen_fixture(name).read_bytes()


def test_logs_size_reads_the_park_and_the_widest_column() -> None:
    assert screen.logs_size(b"no escapes") == (120, 50)
    assert screen.logs_size(b"\x1b[59;1H\x1b[56;3H")[1] == 59
    assert screen.logs_size(b"\x1b[150Gx")[0] >= 150
    assert screen.logs_size(b"\x1b[99999;1H\x1b[1;1H\x1b[99999G") == (120, 50)  # not sizes
    assert screen.render_logs(b"\x1b[H\x1b[190Gend").rows()[0].endswith("end")


def test_a_wide_terminal_is_rendered_whole() -> None:
    # Right-aligned text is drawn after CR + CUF; a full-width rule is plain characters.
    assert screen.logs_size(b"\r\x1b[180Cx")[0] >= 181
    assert screen.logs_size(("─" * 200).encode())[0] >= 200
    wide = screen.render_logs(("\x1b[2;1H" + "─" * 200 + "\r\n\r\x1b[190Cend").encode())
    assert wide.width == 200
    assert wide.rows()[-1].endswith("end")


def test_a_short_park_is_not_the_terminals_size() -> None:
    assert screen.logs_size(b"\x1b[3;1H\x1b[1;3H")[1] == 50


def test_the_palettes_fixed_colours_keep_their_index() -> None:
    row = screen.render(b"\x1b[48;5;16mX\x1b[0m\x1b[38;5;231mY", columns=10, lines=2)
    assert screen.ansi(row.styled_rows()[0]) == "\x1b[0;48;5;16mX\x1b[0;38;5;231mY\x1b[0m"


def test_the_widest_rule_decides_the_width() -> None:
    data = ("─" * 40 + "\r\nreply\r\n" + "─" * 10 + "\r\n").encode()
    assert screen.render_logs(data).width == 40


def test_a_cropped_row_counts_wide_characters_as_two_columns() -> None:
    rendered = screen.render_logs(("─" * 10 + "\r\n漢漢漢漢漢漢").encode())
    assert rendered.rows()[1] == "漢漢漢漢漢"
    assert [screen.plain(row) for row in rendered.styled_rows()] == rendered.rows()


def test_render_logs_crops_to_the_last_rule() -> None:
    rule = "─" * 30
    rendered = screen.render_logs(f"{rule}\r\nshort\x1b[2;40Hfar".encode())
    assert rendered.width == 30
    assert rendered.rows() == [rule, "short"]


def test_wide_output_wraps_at_the_column_count() -> None:
    assert screen.render(b"abcdefghij", columns=4, lines=5).rows() == ["abcd", "efgh", "ij"]


def test_faint_cells_are_tracked_and_cleared() -> None:
    s = screen.Screen(columns=20, lines=3)
    s.feed(b"ab\x1b[2mcd\x1b[22mef\r\n\x1b[2mfaint\x1b[0m line")
    assert s.rows() == ["abcdef", "faint line"]
    assert s.faint() == [frozenset({2, 3}), frozenset({0, 1, 2, 3, 4})]
    s.feed(b"\x1b[1;1Hxy")  # overwritten normal text is not faint any more
    assert s.faint()[0] == frozenset({2, 3})
    s.feed(b"\x1b[1;3H\x1b[2mz")
    assert s.faint()[0] == frozenset({2, 3})
    s.feed(b"\x1b[2;1H\x1b[2K")  # erasing a line forgets its faint cells
    assert s.rows() == ["xyzdef"]
    s.feed(b"\x1b[2J")
    assert s.faint() == []
    s.feed(b"\x1b[2mq\x1bc")  # RIS resets everything
    assert s.rows() == []
    assert s.faint() == []


def test_ranged_erases_keep_the_other_cells() -> None:
    s = screen.Screen(columns=20, lines=3)
    s.feed(b"\x1b[2mab\x1b[22mcd\x1b[2mef\x1b[22m")
    assert s.faint()[0] == frozenset({0, 1, 4, 5})
    s.feed(b"\x1b[1;5H\x1b[K")  # erase to end of line from column 4: ef go, ab stay
    assert s.faint()[0] == frozenset({0, 1})
    s.feed(b"\x1b[1;2H\x1b[1K")  # erase to the beginning: a and b go, cd stays
    assert s.faint() == [frozenset()]
    s.feed(b"\x1b[2;1H\x1b[2mrow2\x1b[22m\r\n\x1b[2mrow3\x1b[22m")
    s.feed(b"\x1b[2;3H\x1b[J")  # from the cursor to the end of the screen
    assert s.faint() == [frozenset(), frozenset({0, 1})]


def test_wrapped_and_scrolled_faint_text_follows_its_cells() -> None:
    s = screen.Screen(columns=6, lines=3)
    s.feed(b"\x1b[2mabcdefgh\x1b[22m")  # wraps after 6 columns
    assert s.rows() == ["abcdef", "gh"]
    assert s.faint() == [frozenset(range(6)), frozenset({0, 1})]
    s.feed(b"\r\nthird\r\nfourth")  # the fourth line scrolls the first one off
    assert s.rows() == ["gh", "third", "fourth"]
    assert s.faint() == [frozenset({0, 1}), frozenset(), frozenset()]
    s.feed(b"\x1b[1;1H\x1bM")  # reverse index at the top scrolls everything down
    assert s.rows() == ["", "gh", "third"]
    assert s.faint()[1] == frozenset({0, 1})


def test_extended_colours_are_not_faint() -> None:
    s = screen.Screen(columns=20, lines=2)
    s.feed(b"\x1b[38;2;100;100;100mdraft\x1b[0m \x1b[38;5;2mx\x1b[48;2;1;2;3my\x1b[2mdim\x1b[22m")
    assert s.rows() == ["draft xydim"]
    assert s.faint() == [frozenset({8, 9, 10})]
    s.feed(b"\x1b[38m\x1b[2mq")  # a bare 38 with nothing after it is harmless; the 2 still counts
    assert s.faint()[0] == frozenset({8, 9, 10, 11})


def test_a_recording_shows_the_placeholder_faint() -> None:
    s = screen.render(screen_fixture("real_idle").read_bytes(), columns=120, lines=40)
    rows = s.rows()
    prompt = next(i for i, row in enumerate(rows) if row.startswith("\u276f"))
    assert "Try" in rows[prompt]
    faint = s.faint()[prompt]
    assert rows[prompt].index("Try") in faint
    assert 0 not in faint  # the mark itself is not faint


def test_a_wide_character_the_crop_cuts_in_half_is_left_out() -> None:
    rendered = screen.render_logs(("─" * 9 + "\r\nab漢漢漢漢").encode())
    assert rendered.width == 9
    assert rendered.rows()[1] == "ab漢漢漢"
    assert sum(cell.width for cell in rendered.styled_rows()[1]) == 8
