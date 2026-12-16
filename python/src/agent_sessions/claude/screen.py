"""Rendering terminal output into a screen (pyte), so `claude logs` and an attach pty read alike.

`claude logs <id>` prints the session's recent terminal output with its escape sequences; a pty
running `claude attach <id>` streams the same thing live. Both are fed to a pyte screen, and the
view parser reads the resulting rows, never the raw bytes.

pyte does not track SGR 2 (faint), and faint is exactly what tells Claude Code's placeholder and
suggested-prompt text from text the user typed (recorded 2026-12-04: `ESC[2m Try "…" ESC[22m`).
`_FaintScreen` records which cells were drawn faint, so a prompt line that is all faint is empty.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import pyte
from pyte.graphics import BG_AIXTERM, BG_ANSI, FG_AIXTERM, FG_ANSI, FG_BG_256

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
            y, x = self.cursor.y, max(self.cursor.x - 1, 0)
            line = self.buffer[y]
            cells = {(y, x)}
            if x > 0 and line[x].data == "":  # a wide character: its own cell, then a stub
                cells.add((y, x - 1))
            if self._faint:
                self.faint_cells |= cells
            else:
                self.faint_cells -= cells
            after = self.cursor.x
            if after < self.columns and line[after].data == "":
                # The stub of a wide character this one has just overwritten: now a blank.
                line[after] = line[after]._replace(data=" ")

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
        self._faint = False
        self.faint_cells.clear()


# What pyte raises on a sequence it parses but cannot handle: a handler that takes no `private`
# marker or fewer parameters, an erase mode it does not know, a parameter that is not a number.
_UNHANDLED = (TypeError, ValueError, LookupError, NameError, AssertionError)


_ABORTS = "\x18\x1a\x1b"  # CAN, SUB and ESC end a sequence early


def _is_final(char: str) -> bool:
    """Does `char` end a control sequence (ECMA-48: `@` to `~`)?"""
    return "@" <= char <= "~"


class _TolerantStream(pyte.ByteStream):
    """A pyte stream that skips a sequence pyte cannot handle, as a terminal does.

    pyte 0.8.2 raises on valid output such as `ESC[?6n`, which would lose the rest of the read:
    https://github.com/Richard-Lynch/agent-sessions/issues/170, and upstream
    https://github.com/selectel/pyte/issues/209.
    """

    _skipping = False  # inside a sequence that failed before its end

    def _send_to_parser(self, data: str) -> bool | None:
        if self._skipping and data not in _ABORTS:
            self._skipping = not _is_final(data)
            return not self._skipping
        self._skipping = False
        try:
            return super()._send_to_parser(data)
        except _UNHANDLED as error:  # pyte has reset its parser
            # A parameter is read at its delimiter, so a bad one can leave the rest still to come.
            self._skipping = isinstance(error, ValueError) and not _is_final(data)
            if self.listener is not None:  # a handler may have moved the cursor before it raised
                self.listener.ensure_hbounds()
                self.listener.ensure_vbounds()
            return not self._skipping


DEFAULT_COLOUR = "default"
# pyte's names for the 16 colours, back to their SGR numbers (the bright ones from 90 and 100).
_FG_CODES = {name: code for code, name in {**FG_ANSI, **FG_AIXTERM}.items()}
_BG_CODES = {name: code for code, name in {**BG_ANSI, **BG_AIXTERM}.items()}
# A 6-hex colour that is one of the 256 palette entries goes out as `38;5;n`: what recordings use.
# Where a value repeats, the fixed cube (16-255) wins over the theme's 16 (`48;5;16` stays 16).
_PALETTE = {colour: index for index, colour in enumerate(FG_BG_256)}
_HEX_DIGITS = 6


@dataclass(frozen=True)
class Style:
    """How a cell is drawn: pyte's colours (a name, a 6-hex value or `default`) and attributes."""

    fg: str = DEFAULT_COLOUR
    bg: str = DEFAULT_COLOUR
    bold: bool = False
    faint: bool = False
    italics: bool = False
    underscore: bool = False
    strikethrough: bool = False
    reverse: bool = False

    def sgr(self) -> str:
        """The SGR parameters that draw this style after a reset (`1;38;5;174`); "" for none."""
        params = [
            code
            for on, code in (
                (self.bold, "1"),
                (self.faint, "2"),
                (self.italics, "3"),
                (self.underscore, "4"),
                (self.reverse, "7"),
                (self.strikethrough, "9"),
            )
            if on
        ]
        params.extend(_colour(self.fg, _FG_CODES, "38"))
        params.extend(_colour(self.bg, _BG_CODES, "48"))
        return ";".join(params)


def _colour(colour: str, names: dict[str, int], extended: str) -> list[str]:
    """One colour's SGR parameters: a named one's number, a palette entry, or truecolor."""
    if colour == DEFAULT_COLOUR:
        return []
    if colour in names:
        return [str(names[colour])]
    if colour in _PALETTE:
        return [extended, "5", str(_PALETTE[colour])]
    if len(colour) == _HEX_DIGITS:
        try:
            rgb = [str(int(colour[i : i + 2], 16)) for i in range(0, _HEX_DIGITS, 2)]
        except ValueError:
            return []
        return [extended, "2", *rgb]
    return []


@dataclass(frozen=True)
class Cell:
    """One character on the screen, its style, and how many columns it takes (2 when wide)."""

    text: str
    style: Style
    width: int = 1


DEFAULT_STYLE = Style()


def ansi(row: Sequence[Cell]) -> str:
    """A styled row as terminal text: one `ESC[0;…m` per change of style, `ESC[0m` at its end."""
    out: list[str] = []
    current = DEFAULT_STYLE
    for cell in row:
        if cell.style != current:
            params = cell.style.sgr()
            out.append(f"\x1b[0;{params}m" if params else "\x1b[0m")
            current = cell.style
        out.append(cell.text)
    if current != DEFAULT_STYLE:
        out.append("\x1b[0m")
    return "".join(out)


def plain(row: Sequence[Cell]) -> str:
    """A styled row's text alone."""
    return "".join(cell.text for cell in row)


@dataclass
class Screen:
    """A terminal of a fixed size that accumulates output.

    `width`, when set, crops every row to that many columns: `render_logs` renders wider than the
    session's terminal (so nothing wraps wrongly) and crops back to the width it really had.
    """

    columns: int = DEFAULT_COLUMNS
    lines: int = DEFAULT_LINES
    width: int | None = None
    _screen: _FaintScreen = field(init=False, repr=False)
    _stream: pyte.ByteStream = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._screen = _FaintScreen(self.columns, self.lines)
        # LNM: a bare LF also returns the carriage, so output captured without ONLCR (a raw pty,
        # a dump written with "\n") lands in column 0 like the real terminal showed it.
        self._screen.set_mode(pyte.modes.LNM)
        self._stream = _TolerantStream(self._screen)

    def feed(self, data: bytes) -> None:
        self._stream.feed(data)

    def rows(self) -> list[str]:
        """Every row, right-trimmed, trailing blank rows dropped (cropped to `width` columns)."""
        # By cell, never pyte's `display`: that raises on a wide character's leftover stub.
        rows = [plain(self._cells(y)) for y in range(self.lines)]
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def styled_rows(self) -> list[tuple[Cell, ...]]:
        """`rows()` with each cell's style: `plain(styled_rows()[i]) == rows()[i]`.

        A wide character is one cell of width 2 (pyte leaves an empty cell after it).
        """
        return [self._cells(y) for y in range(len(self.rows()))]

    def _cells(self, y: int) -> tuple[Cell, ...]:
        """Row `y`'s cells up to `width` columns, trailing blanks dropped."""
        faint = self._screen.faint_cells
        columns = self.columns if self.width is None else min(self.width, self.columns)
        line = self._screen.buffer[y]
        cells: list[Cell] = []
        x = 0
        while x < columns:
            char = line[x]
            if x + 1 == columns < self.columns and char.data and line[x + 1].data == "":
                break  # a wide character the crop cuts in half: left out, as it does not fit
            # A stub after a blank is what an erase left of a wide character, not its second half.
            wide = x + 1 < columns and char.data not in {"", " "} and line[x + 1].data == ""
            style = Style(
                fg=char.fg,
                bg=char.bg,
                bold=char.bold,
                faint=(y, x) in faint,
                italics=char.italics,
                underscore=char.underscore,
                strikethrough=char.strikethrough,
                reverse=char.reverse,
            )
            cells.append(Cell(char.data or " ", style, 2 if wide else 1))
            x += 2 if wide else 1
        # Trailing blanks go even when styled (the user prompt's grey band runs to the edge),
        # as `rows()` right-trims: a pane narrower than the screen should not wrap a band.
        while cells and cells[-1].text.isspace():
            cells.pop()
        return tuple(cells)

    def faint(self) -> list[frozenset[int]]:
        """For each row of `rows()`, the positions in its text that were drawn faint.

        Positions, not columns: a wide character is two columns but one character of the row.
        """
        return [
            frozenset(
                i for i, faint in enumerate(c.style.faint for c in row for _ in c.text) if faint
            )
            for row in self.styled_rows()
        ]

    def text(self) -> str:
        return "\n".join(self.rows())


def render(data: bytes, *, columns: int = DEFAULT_COLUMNS, lines: int = DEFAULT_LINES) -> Screen:
    """`data` played into a fresh screen."""
    screen = Screen(columns=columns, lines=lines)
    screen.feed(data)
    return screen


# Claude Code parks the cursor after every frame: `ESC[<lines>;1H ESC[<lines-3>;3H`. The last park
# gives the terminal's real line count (recorded on 3 recordings and 3 live sessions, 2026-12-13).
_PARK_RE = re.compile(rb"\x1b\[(\d+);1H\x1b\[\d+;\d+H")
_CUP_RE = re.compile(rb"\x1b\[\d+;(\d+)[Hf]")  # cursor position: its column
_CHA_RE = re.compile(rb"\x1b\[(\d+)G")  # cursor to a column
# Right-aligned text (`◐ medium · /effort`): back to column 1, then forward n columns.
_CUF_RE = re.compile(rb"\r\x1b\[(\d+)C")
_RULE_RUN_RE = re.compile(rb"(?:\xe2\x94\x80){8,}")  # a run of `─`, written as plain characters
_RULE_CHAR_BYTES = 3  # `─` is 3 bytes of UTF-8
# Rendered this much wider than the widest column the output moves to, so nothing wraps early.
COLUMN_SLACK = 64
# More than any terminal: a bigger number in the output is not a size.
MAX_SIZE = 1000
# Fewer lines than any real terminal: a park this short is not the terminal's size.
MIN_LINES = 10
_RULE_RE = re.compile(r"^─{8,}")


def logs_size(data: bytes) -> tuple[int, int]:
    """(columns, lines) to render a session's `claude logs` output at, read from the output.

    Lines are the last cursor park's row (else `DEFAULT_LINES`); columns are at least
    `DEFAULT_COLUMNS` and `COLUMN_SLACK` past the widest column the output reaches: a cursor
    move (CUP, CHA, or CR then CUF) or a run of `─` rule characters.
    """
    parks = [int(m[1]) for m in _PARK_RE.finditer(data) if MIN_LINES <= int(m[1]) <= MAX_SIZE]
    lines = parks[-1] if parks else DEFAULT_LINES
    moves = [int(m[1]) for regex in (_CUP_RE, _CHA_RE) for m in regex.finditer(data)]
    moves.extend(int(m[1]) + 1 for m in _CUF_RE.finditer(data))
    moves.extend(len(m[0]) // _RULE_CHAR_BYTES for m in _RULE_RUN_RE.finditer(data))
    widest = max((column for column in moves if column <= MAX_SIZE), default=0)
    return max(DEFAULT_COLUMNS, widest + COLUMN_SLACK), lines


def render_logs(data: bytes) -> Screen:
    """`claude logs` output rendered at the session's own size (`logs_size`).

    Rendering at a wrong size garbles Claude Code's redraws (a status row half over a rule), so
    the screen is rendered wide enough for every cursor move, then cropped to the width of its
    widest rule row (the input box's rules span the terminal; a shorter divider in a reply or a
    dialog does not decide), or left at `columns` without one.
    """
    columns, lines = logs_size(data)
    screen = render(data, columns=columns, lines=lines)
    rules = [len(row) for row in screen.rows() if _RULE_RE.match(row)]
    screen.width = max(rules) if rules else None
    return screen
