"""Rendering terminal output into a screen (pyte), so `claude logs` and an attach pty read alike.

`claude logs <id>` prints the session's recent terminal output with its escape sequences; a pty
running `claude attach <id>` streams the same thing live. Both are fed to a pyte screen, and the
view parser reads the resulting rows, never the raw bytes.

pyte does not track SGR 2 (faint), and faint is exactly what tells Claude Code's placeholder and
suggested-prompt text from text the user typed (recorded 2026-12-04: `ESC[2m Try "…" ESC[22m`).
`_FaintScreen` records which cells were drawn faint, so a prompt line that is all faint is empty.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

import pyte

DEFAULT_COLUMNS = 120
DEFAULT_LINES = 50
_SGR_FAINT = 2
_SGR_RESET = 0
_SGR_NORMAL_INTENSITY = 22
_EXTENDED_COLOUR = {38, 48, 58}  # foreground, background, underline colour introducers
_COLOUR_GROUP = {5: 3, 2: 5}  # `38;5;n` is 3 parameters, `38;2;r;g;b` is 5


class _FaintScreen(pyte.Screen):
    """A pyte screen that also remembers the cells drawn while SGR 2 (faint) was on."""

    def __init__(self, columns: int, lines: int) -> None:
        self.faint_cells: set[tuple[int, int]] = set()
        self._faint = False
        super().__init__(columns, lines)

    def select_graphic_rendition(self, *attrs: int) -> None:
        # An extended colour (`38;5;n`, `38;2;r;g;b`, same for 48 and 58) carries a `2` or `5`
        # that is a colour mode, never an intensity: skip the whole group.
        params = list(attrs or (_SGR_RESET,))
        i = 0
        while i < len(params):
            attr = params[i]
            if attr in _EXTENDED_COLOUR:
                mode = params[i + 1] if i + 1 < len(params) else None
                i += _COLOUR_GROUP.get(mode, 1) if mode is not None else 1
                continue
            if attr == _SGR_FAINT:
                self._faint = True
            elif attr in {_SGR_RESET, _SGR_NORMAL_INTENSITY}:
                self._faint = False
            i += 1
        super().select_graphic_rendition(*attrs)

    def draw(self, data: str) -> None:
        # One character at a time, so the cell recorded is the one pyte really used: a draw that
        # wraps at the right margin continues on the next row, and the cursor says where.
        for char in data:
            super().draw(char)
            cell = (self.cursor.y, max(self.cursor.x - 1, 0))
            if self._faint:
                self.faint_cells.add(cell)
            else:
                self.faint_cells.discard(cell)

    def _forget(self, keep: Callable[[int, int], bool]) -> None:
        self.faint_cells = {c for c in self.faint_cells if keep(*c)}

    def erase_in_line(self, how: int = 0, private: bool = False) -> None:  # ruff: ignore[boolean-type-hint-positional-argument, boolean-default-value-positional-argument] pyte's own signature
        y, x = self.cursor.y, self.cursor.x
        super().erase_in_line(how, private)
        if how == 0:  # to the end of the line
            self._forget(lambda cy, cx: cy != y or cx < x)
        elif how == 1:  # to the beginning of the line
            self._forget(lambda cy, cx: cy != y or cx > x)
        else:
            self._forget(lambda cy, _cx: cy != y)

    def erase_in_display(self, how: int = 0, *args: object, **kwargs: object) -> None:
        y, x = self.cursor.y, self.cursor.x
        super().erase_in_display(how, *args, **kwargs)
        if how == 0:  # from the cursor to the end of the screen
            self._forget(lambda cy, cx: cy < y or (cy == y and cx < x))
        elif how == 1:  # from the start of the screen to the cursor
            self._forget(lambda cy, cx: cy > y or (cy == y and cx > x))
        else:
            self.faint_cells.clear()

    def index(self) -> None:
        """Scrolling up moves every row's faint cells up with it."""
        at_bottom = (
            self.cursor.y == self.margins.bottom
            if self.margins
            else self.cursor.y == self.lines - 1
        )
        super().index()
        if at_bottom:
            self.faint_cells = {(cy - 1, cx) for (cy, cx) in self.faint_cells if cy >= 1}

    def reverse_index(self) -> None:
        """Scrolling down moves every row's faint cells down with it."""
        at_top = self.cursor.y == (self.margins.top if self.margins else 0)
        super().reverse_index()
        if at_top:
            self.faint_cells = {
                (cy + 1, cx) for (cy, cx) in self.faint_cells if cy + 1 < self.lines
            }

    def reset(self) -> None:
        super().reset()
        self.faint_cells.clear()


@dataclass
class Screen:
    """A terminal of a fixed size that accumulates output."""

    columns: int = DEFAULT_COLUMNS
    lines: int = DEFAULT_LINES
    _screen: _FaintScreen = field(init=False, repr=False)
    _stream: pyte.ByteStream = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._screen = _FaintScreen(self.columns, self.lines)
        # LNM: a bare LF also returns the carriage, so output captured without ONLCR (a raw pty,
        # a dump written with "\n") lands in column 0 like the real terminal showed it.
        self._screen.set_mode(pyte.modes.LNM)
        self._stream = pyte.ByteStream(self._screen)

    def feed(self, data: bytes) -> None:
        self._stream.feed(data)

    def rows(self) -> list[str]:
        """Every row, right-trimmed, trailing blank rows dropped."""
        rows = [row.rstrip() for row in self._screen.display]
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def faint(self) -> list[frozenset[int]]:
        """For each row of `rows()`, the columns that were drawn faint."""
        count = len(self.rows())
        return [
            frozenset(x for (y, x) in self._screen.faint_cells if y == row) for row in range(count)
        ]

    def text(self) -> str:
        return "\n".join(self.rows())


def render(data: bytes, *, columns: int = DEFAULT_COLUMNS, lines: int = DEFAULT_LINES) -> Screen:
    """`data` played into a fresh screen."""
    screen = Screen(columns=columns, lines=lines)
    screen.feed(data)
    return screen
