"""The view parser, v1 (spec §9, Codex 15): only what sending and healing need.

From a rendered screen it recognises the prompt line and whether it is empty, an idle prompt, a
permission prompt, shell (`!`) mode and a turn in progress. Anything else is `unrecognised`, and
every action that types into a session is refused on it.

The layout is Claude Code 2.1.311's, recorded on 2026-12-04 (`tests/fixtures/screens/real_*.bin`):

    ──────────────────────────────────── <name> ─      a separator carrying the session name
    ❯ Try "fix typecheck errors"                       the prompt line: U+276F, NBSP, then text;
    ────────────────────────────────────────────       `!` instead of ❯ in shell mode
      ⏸ manual mode on · ← 1 agent                     the status line

Placeholder and suggested-prompt text is drawn FAINT; typed text is not, which is the only way to
tell `❯ run it again` (a suggestion) from text the user half-typed. A turn in progress shows a
spinner line `✢ Making a perception check… (3s · ↓ 12 tokens)`; a permission prompt replaces the
prompt line with `Do you want to …?`, numbered options and `Esc to cancel`.

`blocks` (below `parse_view`, which does not use it) groups a screen's rows into Claude Code's
elements (banner, notices, prompts, replies, tool calls and their output, todo lists, the
permission prompt, the input box, the status line, hints) for the picker's preview pane.
"""

import re
from dataclasses import asdict, dataclass

PROMPT_MARK = "❯"  # ❯
_PROMPT_RE = re.compile(rf"^(?P<mark>[{PROMPT_MARK}>!])[  ]?(?P<text>.*)$")
_SEPARATOR_RE = re.compile(r"^─{8,}(?:\s\S.*\s─+)?\s*$")  # ──── or ──── name ─
_BUSY_RE = re.compile(
    r"^[✢✶✻✽✳·\*]\s.+…\s*\(\d+s\b|^⏺\s.*…\s*$|esc to interrupt",
)
_PERMISSION_RE = re.compile(r"^\s*Do you want to\b|^\s*Esc to cancel\b")
_OPTION_RE = re.compile(rf"^\s*(?:{PROMPT_MARK}\s*)?1\.\s+Yes\b")
_QUEUED_RE = re.compile(r"\bqueued\b", re.IGNORECASE)
# Through `claude attach` the hint is on a row just above the box. In a session that runs in the
# terminal itself it is below it, further down the narrower the window and the longer the status
# line. Matched loosely: a hint that is missed could cost someone the draft they stashed, one seen
# wrongly only refuses a send. Measured with claude 2.1.345, 45 to 160 columns.
_STASHED_RE = re.compile(r"\bdraft stashed\b")
_SHELL_HINT_RE = re.compile(r"!\s+for shell mode")

STASH_ROWS = 3  # how far above the box its hints can be

IDLE = "idle prompt"
BUSY = "turn in progress"
PERMISSION = "permission prompt"
SHELL = "shell mode"
SCROLLED = "pane someone is scrolling back in"  # tmux copy mode: it takes the keys, not claude
UNRECOGNISED = "unrecognised"


@dataclass(frozen=True)
class View:
    """What the parser saw. `kind` is one of IDLE, BUSY, PERMISSION, SHELL or UNRECOGNISED."""

    kind: str
    input_box: bool
    input_text: str
    input_empty: bool
    queued: tuple[str, ...]
    stashed: bool = False  # claude holds a draft put aside with Ctrl+S

    @property
    def recognised(self) -> bool:
        return self.kind != UNRECOGNISED

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {}
        data.update(asdict(self))
        data["recognised"] = self.recognised
        return data


def _input_region(rows: list[str]) -> tuple[int, range] | None:
    """The prompt row's index and the input region's row range.

    Between the last two separators the region is every row (a multi-line draft continues under
    the prompt mark); without separators it is the last `❯` row alone. A bare `❯` row elsewhere is
    an echoed message (the user's prompts are shown that way), so the separators decide whenever
    the layout shows them.
    """
    separators = [i for i, row in enumerate(rows) if _SEPARATOR_RE.match(row)]
    if len(separators) >= 2:  # ruff: ignore[magic-value-comparison] between the last TWO separators
        above, below = separators[-2], separators[-1]
        candidates = [i for i in range(above + 1, below) if _PROMPT_RE.match(rows[i])]
        return (candidates[0], range(above + 1, below)) if candidates else None
    for i in range(len(rows) - 1, -1, -1):
        match = _PROMPT_RE.match(rows[i])
        if match and match["mark"] in {PROMPT_MARK, ">"}:
            return i, range(i, i + 1)
    return None


def _typed_row(row: str, faint: frozenset[int] | None) -> str:
    """A continuation row of the input region: its non-faint text."""
    if faint is None:
        return row.strip()
    return "".join(ch for i, ch in enumerate(row) if i not in faint).strip()


def _typed_text(row: str, faint: frozenset[int] | None) -> str:
    """The text on the prompt line that was NOT drawn faint (placeholders and suggestions are)."""
    match = _PROMPT_RE.match(row)
    if match is None:
        return ""
    start = match.start("text")
    if faint is None:
        return match["text"].strip()
    kept = "".join(ch for i, ch in enumerate(row) if i >= start and i not in faint)
    return kept.strip()


def parse_view(rows: list[str], faint: list[frozenset[int]] | None = None) -> View:
    """Read a rendered screen; `faint` (from `Screen.faint()`) says which cells were dimmed."""
    if any(_PERMISSION_RE.search(row) for row in rows) and any(_OPTION_RE.match(r) for r in rows):
        return View(PERMISSION, input_box=False, input_text="", input_empty=False, queued=())
    region = _input_region(rows)
    if region is None:
        return View(UNRECOGNISED, input_box=False, input_text="", input_empty=False, queued=())
    index, span = region
    row = rows[index]
    mark = _PROMPT_RE.match(row)

    def faint_of(i: int) -> frozenset[int] | None:
        return faint[i] if faint is not None and i < len(faint) else None

    # Every row of the region counts: a draft whose first line is blank still holds text below.
    parts = [_typed_text(row, faint_of(index))] + [
        _typed_row(rows[i], faint_of(i)) for i in span if i != index
    ]
    text = " ".join(part for part in parts if part)
    queued = tuple(r.strip() for r in rows if _QUEUED_RE.search(r) and not _SEPARATOR_RE.match(r))
    if (mark and mark["mark"] == "!") or any(_SHELL_HINT_RE.search(r) for r in rows[index:]):
        kind = SHELL
    elif any(_BUSY_RE.search(r) for r in rows[:index]):
        kind = BUSY
    else:
        kind = IDLE
    beside = rows[max(0, span.start - STASH_ROWS) : span.start]
    beside += rows[span.stop :]
    stashed = any(_STASHED_RE.search(r) for r in beside)
    return View(
        kind,
        input_box=True,
        input_text=text,
        input_empty=text == "",
        queued=queued,
        stashed=stashed,
    )


def contains(rows: list[str], text: str) -> bool:
    """Does the screen show `text` (whitespace-insensitively, anywhere)?"""
    needle = " ".join(text.split())
    haystack = " ".join(" ".join(rows).split())
    return bool(needle) and needle in haystack


# --- elements, for the preview pane (`display.pane`); `parse_view` above does not use them -------

BANNER = "banner"
NOTICE = "notice"
USER = "user"
ASSISTANT = "assistant"
TOOL_CALL = "tool call"
TOOL_OUTPUT = "tool output"
TODO = "todo list"  # a tool's output that is a checklist (`☐ write tests`, `☒ read spec`)
SPINNER = "spinner"
DONE = "done"
PERMISSION_BLOCK = "permission"
INPUT_BOX = "input box"
STATUS = "status"
HINT = "hint"
BLANK = "blank"
OTHER = "other"

_BANNER_RE = re.compile(r"[▐▝][▛▜▝]|Claude Code v\d")
_NOTICE_RE = re.compile(r"^\s*[⚠▎]\s|/remote-control is active")
_USER_RE = re.compile(rf"^{PROMPT_MARK}[  ]\S")
_REPLY_RE = re.compile(r"^⏺\s")
_TOOL_CALL_RE = re.compile(r"^⏺\s+(?:[A-Z][\w.:-]*\(|Running \d+\b|Update Todos\s*$)")
_TOOL_OUTPUT_RE = re.compile(r"^\s+⎿")
_DONE_RE = re.compile(r"^✻\s+\S+ for\s")
_PLAIN_RULE_RE = re.compile(r"^─{8,}\s*$")
_ASKED_RE = re.compile(r"^\s*Do you want to\b")
_CANCEL_RE = re.compile(r"^\s*Esc to cancel\b")
_TODO_RE = re.compile(r"^\s*(?:⎿\s+)?[☐☒☑◻◼✔]\s")
# A row whose text starts this far right is a hint drawn above the input box (`◐ medium · /effort`).
HINT_COLUMN = 40
# A right-aligned hint is indented at least this much (prose continues under 2 to 6 spaces, and
# Claude Code's hints start 30 or more columns in).
HINT_INDENT = 20
# It ends this close to the edge (Claude Code leaves 2 columns free; recorded 2026-12-15).
HINT_MARGIN = 3
# What Claude Code's hints say (the whole row, once its indent is cut): a hint that is right-aligned
# and reads like one is a hint at any pane width, however little indent a narrow screen leaves it.
_HINT_TEXT_RE = re.compile(
    r"^(?:[◐◑◒◓◔◕○●◌◍]\s+\w+\s+·\s+/effort|new task\? /clear\b.*|/memory to free up context)\s*$"
)
# The least indent of a content-matched hint: prose continues under 2 to 6 spaces.
HINT_TEXT_INDENT = 8
_BOX_RULES = 2  # the input box is between the last two rules


@dataclass(frozen=True)
class Block:
    """Rows `start` to `stop` (exclusive) of a screen are one element of Claude Code's layout."""

    kind: str
    start: int
    stop: int


def _permission_span(rows: list[str]) -> range | None:
    """A permission prompt's rows: from the rule above its question through `Esc to cancel`."""
    # The last question with options below it: a reply that says "Do you want to" is not one.
    asked = next(
        (
            i
            for i in range(len(rows) - 1, -1, -1)
            if _ASKED_RE.match(rows[i]) and any(_OPTION_RE.match(r) for r in rows[i:])
        ),
        None,
    )
    if asked is None:
        return None
    start = next((i for i in range(asked, -1, -1) if _PLAIN_RULE_RE.match(rows[i])), asked)
    stop = next((i + 1 for i in range(asked, len(rows)) if _CANCEL_RE.match(rows[i])), len(rows))
    return range(start, stop)


def _box_span(rows: list[str]) -> range | None:
    """The input box: its two rules and the rows between them."""
    separators = [i for i, row in enumerate(rows) if _SEPARATOR_RE.match(row)]
    if _input_region(rows) is None or len(separators) < _BOX_RULES:
        return None
    return range(separators[-_BOX_RULES], separators[-1] + 1)


# Each row kind and the pattern that starts it, tried in this order (a tool call is a reply too).
_ROW_KINDS = (
    (BANNER, _BANNER_RE),
    (NOTICE, _NOTICE_RE),
    (USER, _USER_RE),
    (TOOL_CALL, _TOOL_CALL_RE),
    (ASSISTANT, _REPLY_RE),
    (TOOL_OUTPUT, _TOOL_OUTPUT_RE),
    (DONE, _DONE_RE),
    (SPINNER, _BUSY_RE),
)


def _row_kind(row: str, edge: int | None) -> str:
    """What one row outside the permission prompt and the input box starts.

    A hint (`◐ medium · /effort`, `new task? /clear to save …`) is drawn right-aligned: indented
    and ending at the screen's `edge` (its widest rule), or, without one, far to the right.
    """
    if not row.strip():
        return BLANK
    kind = next((kind for kind, pattern in _ROW_KINDS if pattern.search(row)), OTHER)
    indent = len(row) - len(row.lstrip())
    right_aligned = edge is not None and indent >= HINT_INDENT and len(row) >= edge - HINT_MARGIN
    ends_at_edge = edge is not None and len(row) >= edge - HINT_MARGIN
    worded = (
        ends_at_edge and indent >= HINT_TEXT_INDENT and _HINT_TEXT_RE.match(row.strip()) is not None
    )
    if kind == OTHER and (right_aligned or worded or indent >= HINT_COLUMN):
        return HINT
    return kind


# The kinds whose indented rows below them, up to a blank row, belong to them.
_CONTINUED = frozenset({USER, ASSISTANT, TOOL_CALL, TOOL_OUTPUT, OTHER})
# Runs of these are one block.
_RUNS = frozenset({BANNER, BLANK})


def _continues(kind: str, row: str, following: str) -> bool:
    """Does `row` (of kind `following`) belong to the block of `kind` above it?"""
    if kind in _RUNS:
        return following == kind
    if kind not in _CONTINUED or not row.startswith(" "):
        return False
    # A tool's output (` ⎿`) after its call starts a block of its own.
    return following == OTHER or (following == TOOL_OUTPUT and kind == TOOL_OUTPUT)


def _hints_above_the_box(kinds: list[str], box: range | None) -> list[str]:
    """Only the hints between the conversation and the input box (or the screen's end) stay hints.

    A right-aligned or far-indented row higher up is part of the conversation (a code line, a
    centred heading), so it is `OTHER` there.
    """
    i = box.start if box is not None else len(kinds)
    while i > 0 and kinds[i - 1] in {HINT, BLANK}:
        i -= 1
    return [OTHER if kind == HINT and n < i else kind for n, kind in enumerate(kinds)]


def screen_edge(rows: list[str]) -> int | None:
    """The screen's width as its widest rule row shows it, else None."""
    rules = [len(row) for row in rows if _SEPARATOR_RE.match(row) or _PLAIN_RULE_RE.match(row)]
    return max(rules, default=None)


def blocks(rows: list[str]) -> list[Block]:
    """The screen's rows grouped into elements; every row is in exactly one block, in order.

    The permission prompt and the input box are found first (the rows below the box are the
    status line); then each other row is classified, and indented rows continue the user's
    prompt, a reply, a tool call or its output above them.
    """
    spans: dict[int, tuple[str, int]] = {}
    permission = _permission_span(rows)
    if permission is not None:
        spans[permission.start] = (PERMISSION_BLOCK, permission.stop)
    box = _box_span(rows) if permission is None else None
    if box is not None:
        spans[box.start] = (INPUT_BOX, box.stop)
        if box.stop < len(rows):
            spans[box.stop] = (STATUS, len(rows))
    edge = screen_edge(rows)
    kinds = _hints_above_the_box([_row_kind(row, edge) for row in rows], box)
    out: list[Block] = []
    i = 0
    while i < len(rows):
        if i in spans:
            kind, stop = spans[i]
            out.append(Block(kind, i, stop))
            i = stop
            continue
        kind = kinds[i]
        stop = i + 1
        while stop < len(rows) and stop not in spans and _continues(kind, rows[stop], kinds[stop]):
            stop += 1
        if kind == TOOL_OUTPUT and any(_TODO_RE.match(row) for row in rows[i:stop]):
            kind = TODO
        out.append(Block(kind, i, stop))
        i = stop
    return out
