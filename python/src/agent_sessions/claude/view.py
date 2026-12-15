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
_SHELL_HINT_RE = re.compile(r"!\s+for shell mode")

IDLE = "idle prompt"
BUSY = "turn in progress"
PERMISSION = "permission prompt"
SHELL = "shell mode"
UNRECOGNISED = "unrecognised"


@dataclass(frozen=True)
class View:
    """What the parser saw. `kind` is one of IDLE, BUSY, PERMISSION, SHELL or UNRECOGNISED."""

    kind: str
    input_box: bool
    input_text: str
    input_empty: bool
    queued: tuple[str, ...]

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
    return View(kind, input_box=True, input_text=text, input_empty=text == "", queued=queued)


def contains(rows: list[str], text: str) -> bool:
    """Does the screen show `text` (whitespace-insensitively, anywhere)?"""
    needle = " ".join(text.split())
    haystack = " ".join(" ".join(rows).split())
    return bool(needle) and needle in haystack


def input_region(rows: list[str]) -> range | None:
    """The row range of the input region (between the last two separators), or None."""
    found = _input_region(rows)
    return found[1] if found else None


def is_separator(row: str) -> bool:
    """Is this row a rule line (`────` or `──── name ─`)?"""
    return bool(_SEPARATOR_RE.match(row))
