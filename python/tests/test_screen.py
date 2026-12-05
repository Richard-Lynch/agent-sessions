"""Rendering escape-laden output into rows, with the faint cells remembered."""

from agent_sessions.claude import screen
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
