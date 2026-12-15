"""Drawing a session for the picker's preview pane: fitted to the pane, styled like Claude Code.

The pane is `FZF_PREVIEW_COLUMNS` wide and `FZF_PREVIEW_LINES` high; fzf cuts a longer row at the
pane's edge, so every row here is wrapped to the width first (a hanging indent keeps a wrapped
row's continuation under its text) and only the bottom rows that fit are kept.

`conversation` draws a session that has no live screen from its transcript's last turns: the
person's prompts after `❯`, the agent's replies after `⏺` with a small markdown-lite styler
(headings and `**bold**` bold, code fences dim and indented, `+`/`-` lines in a fence green and
red), and each reply's tool calls in one dim `⎿` row.
"""

import re
import unicodedata
from collections.abc import Sequence

from agent_sessions.claude.terminal_text import printable
from agent_sessions.claude.transcripts import ASSISTANT, Turn

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
PROMPT_MARK = "❯"
REPLY_MARK = "⏺"
TOOLS_MARK = "⎿"
ELLIPSIS = "…"
# A wrapped row's continuation is indented like the row, up to this many columns.
MAX_HANGING_INDENT = 6
# A person's prompt shows at most this many rows; an older reply this many (the last, all).
PROMPT_ROWS = 4
REPLY_ROWS = 12
# Below this a pane is too narrow to wrap into: rows are cut instead.
MIN_COLUMNS = 8
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_BOLD_SPAN_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_FENCE = "```"
_CARD_LABELS = "state|where|agents|backend|attached|account|worktree|folder|id|started|agent|user"
_CARD_LABEL_RE = re.compile(rf"^(?:{_CARD_LABELS}) +(?=\S)")
# Zero-width space and joiner, and the emoji presentation selector: no cell of their own.
_ZERO_WIDTH = frozenset(map(chr, (0x200B, 0x200D, 0xFE0F)))


def cell_width(char: str) -> int:
    """The terminal cells `char` takes: 2 for a wide (East Asian) one, 0 for a combining one."""
    if unicodedata.combining(char) or char in _ZERO_WIDTH:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def width(text: str) -> int:
    """The cells `text` takes on a terminal, its escape sequences left out."""
    return sum(cell_width(ch) for ch in _ANSI_RE.sub("", text))


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _cut(text: str, cells: int) -> tuple[str, str]:
    """`text` split where its first part fills at most `cells` cells (at least one character)."""
    used = 0
    for i, ch in enumerate(text):
        used += cell_width(ch)
        if used > cells:
            return (text[:i], text[i:]) if i else (text[:1], text[1:])
    return text, ""


def crop(text: str, columns: int) -> str:
    """`text` (plain) cut to `columns` cells, ending in `…` when it was cut."""
    if width(text) <= columns:
        return text
    return _cut(text, max(columns - 1, 0))[0] + ELLIPSIS


def wrap(text: str, columns: int, *, indent: int | None = None, words: bool = True) -> list[str]:
    """One plain row of `text` wrapped to `columns` cells.

    Continuation rows are indented by `indent`, else by the row's own leading spaces (at most
    `MAX_HANGING_INDENT`). With `words`, a row breaks at its last space when it has one past the
    indent; otherwise (or without `words`) it breaks at the cell.
    """
    text = text.rstrip()
    if columns < MIN_COLUMNS:
        return [crop(text, max(columns, 1))]
    if indent is None:
        indent = min(len(text) - len(text.lstrip(" ")), MAX_HANGING_INDENT)
    indent = min(indent, columns // 2)
    rows: list[str] = []
    rest = text
    room = columns
    while width(rest) > room:
        head, tail = _cut(rest, room)
        if words and tail and not tail.startswith(" "):
            space = head.rfind(" ")
            if space > indent:  # a space in the indent (or a card's label) is no place to break
                head, tail = head[:space], head[space + 1 :] + tail
        rows.append(head.rstrip())
        rest = " " * indent + tail.lstrip(" ")
        room = columns
    rows.append(rest)
    return rows


def wrap_card(lines: Sequence[str], columns: int) -> list[str]:
    """The picker's card fitted to the pane: a labelled line continues under its value."""
    out: list[str] = []
    for line in map(printable, lines):
        label = _CARD_LABEL_RE.match(line)
        out.extend(wrap(line, columns, indent=label.end() if label else 2))
    return out


def _bold_spans(row: str, after: str) -> str:
    """`**bold**` in `row` drawn bold (the markers dropped); `after` restores the row's style."""
    return _BOLD_SPAN_RE.sub(lambda m: f"{BOLD}{m[1]}{RESET}{after}", row)


def _markdown(text: str, columns: int, *, colour: bool) -> list[str]:
    """A reply's text, wrapped, after `⏺ ` and indented under it, in markdown-lite styling."""
    out: list[str] = []
    fenced = False
    first = True
    for line in text.splitlines():
        if line.strip().startswith(_FENCE):
            fenced = not fenced
            continue
        lead = f"{REPLY_MARK} " if first else "  "
        first = False
        if fenced:
            style = DIM
            if line.startswith("+"):
                style = GREEN
            elif line.startswith("-"):
                style = RED
            body = f"    {line}"
            rows = wrap(lead + body, columns, indent=6, words=False)
            out.extend(f"{style}{row}{RESET}" if colour else row for row in rows)
            continue
        heading = _HEADING_RE.match(line)
        prose = line[heading.end() :] if heading else line
        for row in wrap(lead + prose, columns, indent=2):
            if not colour:
                out.append(_BOLD_SPAN_RE.sub(r"\1", row))
            elif heading:
                out.append(f"{BOLD}{_BOLD_SPAN_RE.sub(r'\1', row)}{RESET}")
            else:
                out.append(_bold_spans(row, ""))
    return out


def _capped(rows: list[str], cap: int | None, columns: int, *, colour: bool) -> list[str]:
    if cap is None or len(rows) <= cap:
        return rows
    more = crop(f"  {ELLIPSIS} +{len(rows) - cap + 1} lines", columns)
    return [*rows[: cap - 1], f"{DIM}{more}{RESET}" if colour else more]


def _turn_rows(turn: Turn, columns: int, *, colour: bool, last: bool) -> list[str]:
    # `transcripts` already made its turns printable; a Turn from anywhere else is made so here.
    turn = Turn(turn.role, printable(turn.text), tuple(map(printable, turn.tools)))
    if turn.role != ASSISTANT:
        rows: list[str] = []
        for i, line in enumerate(turn.text.splitlines() or [""]):
            rows.extend(wrap(f"{PROMPT_MARK if i == 0 else ' '} {line}", columns, indent=2))
        rows = _capped(rows, PROMPT_ROWS, columns, colour=False)
        return [f"{BOLD}{row}{RESET}" for row in rows] if colour else rows
    rows = _markdown(turn.text, columns, colour=colour) if turn.text else []
    rows = _capped(rows, None if last else REPLY_ROWS, columns, colour=colour)
    if turn.tools:
        calls = crop(f"  {TOOLS_MARK}  {' · '.join(turn.tools)}", columns)
        rows.append(f"{DIM}{calls}{RESET}" if colour else calls)
    return rows


def conversation(
    turns: Sequence[Turn], *, columns: int, lines: int, colour: bool = True
) -> list[str]:
    """The last `turns` drawn as Claude Code shows them, newest at the bottom, in `lines` rows.

    Prompts are bold and cut to `PROMPT_ROWS`; replies older than the last are cut to
    `REPLY_ROWS`; turns are a blank row apart. Every row fits `columns` cells.
    """
    out: list[str] = []
    for i, turn in enumerate(turns):
        rows = _turn_rows(turn, columns, colour=colour, last=i == len(turns) - 1)
        if not rows:
            continue
        if out:
            out.append("")
        out.extend(rows)
    return out[-lines:] if lines > 0 else []
