"""Drawing a session for the picker's preview pane: fitted to the pane, styled like Claude Code.

The pane is `FZF_PREVIEW_COLUMNS` wide and `FZF_PREVIEW_LINES` high; fzf cuts a longer row at the
pane's edge, so every row here is wrapped to the width first (a hanging indent keeps a wrapped
row's continuation under its text) and only the bottom rows that fit are kept.

`conversation` draws a session that has no live screen from its transcript's last turns: the
person's prompts after `❯`, the agent's replies after `⏺` with a small markdown-lite styler
(headings and `**bold**` bold, code fences dim and indented, `+`/`-` lines in a fence green and
red), and each reply's tool calls in one dim `⎿` row.

`pane` draws a live session's screen: its rows grouped into Claude Code's elements
(`view.blocks`), the boilerplate around the conversation left out or reduced, the permission
prompt pinned on top, and the screen's own colours kept.
"""

import re
import unicodedata
from collections.abc import Sequence

from agent_sessions.claude import screen, view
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


WIDE = 2  # the cells a wide (East Asian) character takes


def cell_width(char: str) -> int:
    """The terminal cells `char` takes: 2 for a wide (East Asian) one, 0 for a combining one."""
    if unicodedata.combining(char) or char in _ZERO_WIDTH:
        return 0
    return WIDE if unicodedata.east_asian_width(char) in {"W", "F"} else 1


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


# --- a live screen, for the preview pane ----------------------------------------------------------

# A tool's output longer than this shows its first rows and how many more there were.
TOOL_OUTPUT_ROWS = 6
WAITING = "▲ waiting for permission"
_RULE_CHARS = frozenset("─╌")
_DROPPED = frozenset({view.BANNER, view.NOTICE, view.HINT})


def _is_rule(text: str) -> bool:
    """A row drawn as a horizontal rule (`────`, `╌╌╌╌`, or `──── name ─`)."""
    stripped = text.strip()
    return len(stripped) >= MIN_COLUMNS and stripped[:MIN_COLUMNS] in {"─" * 8, "╌" * 8}


def _plain_cells(text: str, style: screen.Style = screen.DEFAULT_STYLE) -> tuple[screen.Cell, ...]:
    return tuple(screen.Cell(ch, style, cell_width(ch)) for ch in text)


DIM_STYLE = screen.Style(faint=True)
ALERT_STYLE = screen.Style(fg="red", bold=True)


def _rule(row: tuple[screen.Cell, ...], columns: int) -> tuple[screen.Cell, ...]:
    """A rule row redrawn across the pane, in its own glyph and colour."""
    first = next((cell for cell in row if cell.text in _RULE_CHARS), None)
    if first is None:
        return row
    return tuple(screen.Cell(first.text, first.style) for _ in range(columns))


def _restyled(row: tuple[screen.Cell, ...], style: screen.Style) -> tuple[screen.Cell, ...]:
    return tuple(screen.Cell(cell.text, style, cell.width) for cell in row)


def _printable_cells(row: tuple[screen.Cell, ...]) -> tuple[screen.Cell, ...]:
    """A row's cells with any control character taken out (pyte cells hold none, but be sure)."""
    out = []
    for cell in row:
        text = printable(cell.text).replace("\n", "")
        if text:
            out.append(screen.Cell(text, cell.style, cell.width))
    return tuple(out)


def _wrap_cells(row: tuple[screen.Cell, ...], columns: int) -> list[tuple[screen.Cell, ...]]:
    """A styled row hard-wrapped at `columns` cells, continuing under its own indent (max 6)."""
    text = screen.plain(row)
    lead = _text_indent(text)  # `❯ prompt`, `⏺ reply`, `- item`: continue under the text
    indent = min(lead, MAX_HANGING_INDENT, columns // 2)
    pad = _plain_cells(" " * indent)
    out: list[tuple[screen.Cell, ...]] = []
    current: list[screen.Cell] = []
    used = 0
    for cell in row:
        if used + cell.width > columns and current:
            # Break after the last space past the indent, else at the cell.
            space = max((i for i, c in enumerate(current) if c.text == " "), default=-1)
            floor = indent if out else lead
            if space > floor and cell.text != " ":
                carried = current[space + 1 :]
                out.append(tuple(current[:space]))
            else:
                carried = []
                out.append(tuple(current))
            if cell.text == " " and not carried:
                current, used = list(pad), indent
                continue
            current = [*pad, *carried]
            used = indent + sum(c.width for c in carried)
            if used + cell.width > columns:  # a wide character after a long carried word
                out.append(tuple(current))
                current, used = list(pad), indent
        current.append(cell)
        used += cell.width
    out.append(tuple(current))
    return out


def _crop_cells(row: tuple[screen.Cell, ...], columns: int) -> tuple[screen.Cell, ...]:
    """A single-line row (the status line) cut to `columns`, ending in `…` when cut."""
    if sum(cell.width for cell in row) <= columns:
        return row
    kept: list[screen.Cell] = []
    used = 0
    for cell in row:
        if used + cell.width > columns - 1:
            break
        kept.append(cell)
        used += cell.width
    style = kept[-1].style if kept else screen.DEFAULT_STYLE
    return (*kept, screen.Cell(ELLIPSIS, style))


def _draw(row: tuple[screen.Cell, ...], *, colour: bool) -> str:
    return screen.ansi(row) if colour else screen.plain(row)


def pane(rendered: screen.Screen, *, columns: int, lines: int, colour: bool = True) -> list[str]:
    """A live session's screen fitted to the preview pane, Claude Code's chrome trimmed.

    The welcome banner, notices, the hints above the input box and an empty input box are left
    out; typed input keeps its box, the status line one dimmed row. A tool's output over
    `TOOL_OUTPUT_ROWS` rows is folded. A waiting permission prompt comes first, under a bold red
    `▲ waiting for permission`. Runs of blank rows become one; every row is wrapped (rules are
    redrawn) to `columns`, and the bottom rows are kept so that at most `lines` rows show.
    """
    if lines <= 0:
        return []
    columns = max(columns, MIN_COLUMNS)
    rows = rendered.rows()
    styled = rendered.styled_rows()
    input_empty = view.parse_view(rows, rendered.faint()).input_empty
    pinned: list[tuple[screen.Cell, ...]] = []
    body: list[tuple[screen.Cell, ...]] = []
    edge = view.screen_edge(rows)
    for block in view.blocks(rows):
        if block.kind in _DROPPED or (block.kind == view.INPUT_BOX and input_empty):
            continue
        texts = rows[block.start : block.stop]
        cells = [_printable_cells(row) for row in styled[block.start : block.stop]]
        if block.kind == view.PERMISSION_BLOCK:
            pinned.extend(_permission(texts, cells, columns))
        else:
            body.extend(_element(block.kind, texts, cells, columns, edge))
    fitted_pin = _fit(pinned, columns)
    fitted_body = _fit(body, columns)
    if len(fitted_pin) > lines:  # the banner, then from the question on (its options first)
        asked = next(
            (i for i, row in enumerate(fitted_pin) if "Do you want to" in screen.plain(row)), 1
        )
        fitted_pin = fitted_pin[:1] + fitted_pin[max(asked, 1) :][: lines - 1]
    if fitted_pin and fitted_body and len(fitted_pin) < lines:
        fitted_pin.append(())  # a blank row between the pinned prompt and the screen
    room = max(lines - len(fitted_pin), 0)
    shown = fitted_pin + (fitted_body[-room:] if room else [])
    return [_draw(row, colour=colour) for row in shown]


Cells = tuple[screen.Cell, ...]


def _permission(texts: list[str], cells: list[Cells], columns: int) -> list[Cells]:
    """The permission prompt under its red banner: its question red, its rules redrawn."""
    out = [_plain_cells(WAITING, ALERT_STYLE)]
    for text, row in zip(texts, cells, strict=True):
        if _is_rule(text):
            out.append(_rule(row, columns))
        elif text.strip().startswith("Do you want to"):
            out.append(_restyled(row, ALERT_STYLE))
        else:
            out.append(row)
    return out


def _element(
    kind: str, texts: list[str], cells: list[Cells], columns: int, edge: int | None
) -> list[Cells]:
    """One element of the screen as the pane shows it.

    The status line is one dimmed row, a typed input box keeps its rules (redrawn at the pane's
    width), a tool's long output is folded, prose Claude Code wrapped at the screen's `edge` is
    rejoined; anything else shows as it is.
    """
    if kind == view.STATUS:
        first = next((row for row in cells if row), ())
        return [_crop_cells(_restyled(first, DIM_STYLE), columns)]
    if kind == view.INPUT_BOX:
        return [
            _rule(row, columns) if _is_rule(text) else row
            for text, row in zip(texts, cells, strict=True)
        ]
    if kind == view.TOOL_OUTPUT and len(cells) > TOOL_OUTPUT_ROWS:
        more = f"      {ELLIPSIS} +{len(cells) - TOOL_OUTPUT_ROWS + 1} lines"
        return [*cells[: TOOL_OUTPUT_ROWS - 1], _plain_cells(more, DIM_STYLE)]
    cells = [
        _rule(row, columns) if _is_rule(text) else row
        for text, row in zip(texts, cells, strict=True)
    ]
    if kind in _PROSE and edge is not None:
        return _reflowed(cells, edge)
    return cells


# Prose Claude Code wrapped at its own width: rejoined before it is wrapped at the pane's.
_PROSE = frozenset({view.USER, view.ASSISTANT, view.OTHER})
# A row starting like this (after its indent) is a mark or a list item: its text starts after it.
_LEAD_RE = re.compile(r"^(?:[❯⏺※•*⎿✻✶✢✳✽·!>-]|\d+[.)])\s+")
# A row starting like this begins something new (a list item, a heading, a table, a fence).
_NEW_ITEM_RE = re.compile(r"^(?:[•*-]\s|\d+[.)]\s|#|\||```|[│┌├└┬┼┴┐┘┤╭╰─])")
_BOX_RE = re.compile(r"^[│┌├└┬┼┴┐┘┤╭╰─]")  # a table or box Claude Code drew: never prose


# Signs that a row is code, not a sentence. A lone character is no sign: prose names `fetch_all()`,
# writes `timeout = 30`, quotes `[1]` and `$5`, ends a row in `;` and starts one with `return`.
_OPERATORS = frozenset(
    [
        "=",
        "==",
        "!=",
        "<=",
        ">=",
        "+=",
        "-=",
        "*=",
        "/=",
        "->",
        "=>",
        "&&",
        "||",
        "+",
        "*",
        "/",
        "%",
        "|",
        "&",
        "<",
        ">",
        ":=",
        "::",
    ]
)
# A plain word, or a number (`12`, `$5`, `[1]`, `09:30`): what a sentence is made of.
_WORD_RE = re.compile(
    r"^(?:\(?[^\W\d_]+(?:['’-][^\W\d_]+)*|[\[(]?[$€£]?\d[\d.,:%/]*[\])]?)[.,;:!?)]*$"
)
_CALL_RE = re.compile(r"^[\w.]+\(.*\)[;:]?$")  # a whole row that is `name(...)`
_ASSIGN_RE = re.compile(r"^[A-Za-z_][\w.\[\]]*\s*(?:[-+*/%|&^]|\*\*|//|<<|>>)?=(?!=)\s*\S")
_FLAG_RE = re.compile(r"^-{1,2}[A-Za-z]")
_KEYWORD_RE = re.compile(
    r"^(?:def|class|import|from|return|const|let|var|function|fn|func|elif|else|async|await"
    r"|yield|lambda|print|sudo|npm|pip|git|SELECT|INSERT|CREATE|UPDATE|DELETE|package|use|pub)\b"
)
_KEY_RE = re.compile(r"^(?:[\w-]+|\"[\w-]+\"):(?:\s|$)")  # `key: value` (YAML, JSON), weak
# `name(` still open where the row ends (a call that runs on); prose closes its parentheses.
_CALLISH_RE = re.compile(r"\w\(")  # `name(`: with an assignment before it, a statement
_OPEN_CALL_RE = re.compile(r"\w\([^)]*$")
_HANGUL_RE = re.compile("[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_CODE_STARTS = ("}", "{", "$ ", "//", "#!")
_CODE_ENDS = ("{", "\\", "(")
# How far from a row its neighbours' signs count, and how many weak signs make a block.
_NEIGHBOURS = 2
# A row of at least this many tokens, this share of them plain words, has the shape of a sentence.
_SENTENCE_TOKENS = 5
_SENTENCE_WORDS = 0.85
_WEAK_ROWS = 2


def _is_sentence(tokens: list[str]) -> bool:
    """Do these tokens have the shape of a sentence: mostly plain words, flags and operators aside?

    A sentence may name `--dry-run` or write `a < b` and still be a sentence, so flags and
    operators count neither for nor against the share of plain words.
    """
    core = [t for t in tokens if t not in _OPERATORS and _FLAG_RE.match(t) is None]
    words = sum(_WORD_RE.match(t) is not None for t in core)
    return len(core) >= _SENTENCE_TOKENS and words >= len(core) * _SENTENCE_WORDS


def _is_code_row(text: str) -> bool:
    """Does this one row (its indent and mark cut) carry a strong sign of being code?"""
    body = text.strip()
    tokens = body.split()
    if not tokens:
        return False
    sentence = _is_sentence(tokens)
    operators = sum(t in _OPERATORS for t in tokens)
    flags = sum(_FLAG_RE.match(t) is not None for t in tokens)
    return (
        body.endswith(_CODE_ENDS)
        or body.startswith(_CODE_STARTS)
        or _CALL_RE.match(body) is not None
        or _OPEN_CALL_RE.search(body) is not None
        or (_ASSIGN_RE.match(body) is not None and _CALLISH_RE.search(body) is not None)
        or (
            not sentence
            and (
                body.endswith(";")
                or _ASSIGN_RE.match(body) is not None
                or operators >= 1
                or flags >= _WEAK_ROWS
                or _KEYWORD_RE.match(body) is not None
            )
        )
    )


def _code_rows(texts: list[str]) -> list[bool]:
    """Which rows are code: a strong sign in the row or just beside it, or a run of `key: value`.

    A strong sign is a statement or call, a line ending in an opening bracket or a backslash,
    and, in a row that is not shaped like a sentence, flags, operators, a trailing `;` or a
    keyword at the start. A sentence that merely names `fetch_all()` or `--dry-run`, or writes
    `a < b`, is prose. The sign reaches the `_NEIGHBOURS` rows around it, but stops at a blank
    row, at a new list item and at a row shaped like a sentence (which is prose, whatever is
    next to it).
    """
    bodies = [t[_text_indent(t) :] for t in texts]
    strong = [_is_code_row(b) for b in bodies]
    weak = [_KEY_RE.match(b.strip()) is not None for b in bodies]
    stops = [
        not b.strip() or _NEW_ITEM_RE.match(t.lstrip(" ")) is not None or _is_sentence(b.split())
        for t, b in zip(texts, bodies, strict=True)
    ]
    out: list[bool] = []
    for i in range(len(texts)):
        spread = False
        if not stops[i]:
            for step in (-1, 1):
                for j in range(i + step, i + step * (_NEIGHBOURS + 1), step):
                    if not 0 <= j < len(texts) or stops[j]:
                        break
                    spread = spread or strong[j]
        near = range(max(i - _NEIGHBOURS, 0), min(i + _NEIGHBOURS, len(texts) - 1) + 1)
        out.append(strong[i] or spread or sum(weak[j] for j in near) >= _WEAK_ROWS)
    return out


def _unspaced(char: str) -> bool:
    """Is `char` a wide character of a script written without spaces (Hangul has them)?"""
    return cell_width(char) == WIDE and not _HANGUL_RE.match(char)


def _text_indent(text: str) -> int:
    """Where a row's text starts: past its indent and any mark or list bullet."""
    stripped = text.lstrip(" ")
    lead = _LEAD_RE.match(stripped)
    return len(text) - len(stripped) + (lead.end() if lead else 0)


def _reflowed(cells: list[Cells], edge: int) -> list[Cells]:
    """Rows Claude Code soft-wrapped at `edge` joined back into one, so the pane can rewrap them.

    A row is joined to the one above when it continues under that row's text (same indent, not a
    new list item, heading or table row) and its first word could not have fitted on that row:
    so Claude Code wrapped there, rather than the text ending (a short code line, a table row).
    Rows with strong signs of code, or next to rows that have (see `_code_rows`), are not joined:
    code that happens to end at the edge stays on its own rows. Two wide characters meeting at a
    join get no space between them.
    """
    out: list[Cells] = []
    above = ""  # the screen row last added (to `out[-1]`, which may hold several)
    indent = 0  # where the text of `out[-1]` starts
    code = _code_rows([screen.plain(row) for row in cells])
    for n, row in enumerate(cells):
        text = screen.plain(row)
        stripped = text.lstrip(" ")
        start = len(text) - len(stripped)
        first_word = stripped.split(" ", 1)[0]
        continues = (
            bool(out)
            and bool(stripped)
            and width(above) + 1 + width(first_word) > edge
            and start == indent
            and not _NEW_ITEM_RE.match(stripped)
            and not _BOX_RE.match(above.lstrip(" "))
            and not code[n]
            and not code[n - 1]
            # Highlighted code after prose starts in another colour than the prose ended in.
            and row[start].style.fg == out[-1][-1].style.fg
        )
        if continues:
            wide = _unspaced(above[-1]) and _unspaced(stripped[0])
            gap = () if wide else (screen.Cell(" ", screen.DEFAULT_STYLE),)
            out[-1] = (*out[-1], *gap, *row[start:])
        else:
            out.append(row)
            indent = _text_indent(text)
        above = text
    return out


def _fit(rows: list[tuple[screen.Cell, ...]], columns: int) -> list[tuple[screen.Cell, ...]]:
    """Blank runs collapsed to one, blank rows trimmed at both ends, every row wrapped."""
    out: list[tuple[screen.Cell, ...]] = []
    for row in rows:
        blank = not screen.plain(row).strip()
        if blank and (not out or not screen.plain(out[-1]).strip()):
            continue
        out.extend(_wrap_cells(row, columns) if not blank else [()])
    while out and not screen.plain(out[-1]).strip():
        out.pop()
    return out
