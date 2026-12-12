"""The fzf picker: `ccs list` on a terminal, and any session argument left out on the command line.

Each fzf line is the aligned, coloured row the picker shows, then hidden tab-separated fields: the
session's ref (the key a pick returns) and the preview card. fzf runs with cc's own options and
`[picker]` only: `FZF_DEFAULT_OPTS` and friends are removed from its environment, so the picker
looks the same whatever the shell sets.
"""

import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from agent_sessions import core
from agent_sessions.claude.process import clean_env
from agent_sessions.claude.state import TRANSCRIPT_KIND, State
from agent_sessions.config import PickerConfig
from agent_sessions.registry import NO_PLACEMENT

# What the shell may set for fzf; the picker never inherits it.
AMBIENT_FZF = ("FZF_DEFAULT_OPTS", "FZF_DEFAULT_OPTS_FILE", "FZF_DEFAULT_COMMAND")
# The card's lines travel in one hidden field, joined by this (a control character no name has).
CARD_SEP = "\x1f"
# The last hidden field: what the preview shows for the row.
SCREEN = "screen"
CARD = "card"
# fzf exits 1 when nothing matched and 130 when cancelled; anything else is fzf failing.
FZF_NOTHING_PICKED = frozenset({1, 130})
FZF_MINIMUM = "0.42"  # --info=inline-right
# The card lines whose values make the preview's title, above a live screen.
TITLE_LABELS = ("state ", "where ", "account ")
NAME_WIDTH = 28
REPO_WIDTH = 22

_RESET = "\x1b[0m"
_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
_RED = "\x1b[31m"
# STATE: a glyph, a short word, a colour (SGR).
_STATES: dict[State, tuple[str, str, str]] = {
    State.WAITING: ("▲", "wait", "1;35"),
    State.BUSY: ("◐", "busy", "33"),
    State.IDLE: ("●", "idle", "32"),
    State.SHELL: ("$", "shell", "36"),
    State.FAILED: ("✗", "fail", "31"),
    State.DEAD: ("✗", "dead", "2;31"),
    State.STOPPED: ("○", "stop", "2"),
    State.UNKNOWN: ("?", "?", "2"),
}


@dataclass(frozen=True)
class Pick:
    """What the picker returned: the key pressed (`enter` or `ctrl-x`) and the session's ref."""

    key: str
    ref: str


def short_state(state: State) -> str:
    glyph, word, colour = _STATES[state]
    return f"\x1b[{colour}m{glyph} {word}{_RESET}"


def short_where(where: str) -> str:
    """`bg`, `vscode`, `iterm`, `tmux:cc:1.0`…: the WHERE column, abbreviated."""
    if where == "background":
        return "bg"
    if where == NO_PLACEMENT:
        return ""
    if where.endswith(" (external)"):
        return where.removesuffix(" (external)").replace(" ", "").lower()
    return where


def _fit(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _cells(row: core.Row, *, account: bool, now: float) -> list[tuple[str, str]]:
    """(plain text, how it is drawn) per column, so widths come from the plain text."""
    s = row.session
    name = _fit(s.name or "(unnamed)", NAME_WIDTH)
    state = short_state(s.state)
    _, word, _ = _STATES[s.state]
    cells = [(name, f"{_BOLD}{name}{_RESET}"), (f"x {word}", state)]
    if account:
        cells.append((s.account, s.account))
    repo = _fit(Path(s.cwd).name or s.cwd or "?", REPO_WIDTH)
    where = short_where(row.where)
    shown = f"{_DIM}{where}{_RESET}" if where == "bg" else where
    if row.rc == "down":  # Remote Control is down: the phone cannot reach it
        where, shown = f"{where} rc✗".lstrip(), f"{shown} {_RED}rc✗{_RESET}".lstrip()
    cells.append((repo, repo))
    cells.append((where, shown))
    age = core.age(s.started_at_ms, now)
    cells.append((age, f"{_DIM}{age}{_RESET}"))
    return cells


def card(row: core.Row, action: str | None = None) -> list[str]:
    """The preview for a session whose screen cannot be shown: what it is and what enter does.

    `action` is what enter does when the picker answers a command (`stop it`, `peek`…); without
    it, enter attaches or resumes, as in `ccs list`.
    """
    s = row.session
    lines = [
        f"{s.name or '(unnamed)'}",
        f"state    {s.state.value}",
        f"where    {row.where}",
    ]
    if s.account:
        lines.append(f"account  {s.account}")
    lines.extend([f"folder   {s.cwd}", f"id       {s.ref}"])
    if row.last:
        lines.extend(["", f"last prompt: {row.last}"])
    lines.append("")
    if action is not None:
        lines.append(f"enter: {action}")
    elif s.background and s.live:
        lines.append("enter: attach (Ctrl+Z returns)")
    elif s.background or s.kind == TRANSCRIPT_KIND:
        lines.append("enter: resume it, then attach")
    else:
        where = short_where(row.where) or "an unknown place"
        lines.append(f"it runs in {where}, outside cc: attach there, or `ccs adopt` it")
    return lines


def lines(listing: core.Listing, now: float | None = None, action: str | None = None) -> list[str]:
    """The column header, then one fzf line per row: drawn row, ref, card, and what to preview.

    The last field is `screen` for a live background session (the preview shows its screen) and
    `card` for any other (the preview shows the card without asking claude).
    """
    now = time.time() if now is None else now
    account = listing.account_column
    titles = [
        "NAME",
        "x STATE",
        *(["ACCOUNT"] if account else []),
        "REPO",
        "WHERE",
        "AGE",
    ]
    table = [_cells(row, account=account, now=now) for row in listing.rows]
    widths = [
        max([len(title), *(len(cells[i][0]) for cells in table)]) for i, title in enumerate(titles)
    ]
    header = "  ".join(
        title.removeprefix("x ").ljust(widths[i]) for i, title in enumerate(titles)
    ).rstrip()
    out = [f"{_DIM}{header}{_RESET}\t\t\t"]
    for row, cells in zip(listing.rows, table, strict=True):
        drawn = "  ".join(
            shown + " " * (widths[i] - len(plain)) for i, (plain, shown) in enumerate(cells)
        ).rstrip()
        shows = SCREEN if row.session.background and row.session.live else CARD
        out.append(f"{drawn}\t{row.session.ref}\t{CARD_SEP.join(card(row, action))}\t{shows}")
    return out


def fzf_argv(
    fzf: str,
    settings: PickerConfig,
    *,
    preview: str | None,
    header: str,
    keys: tuple[str, ...],
) -> list[str]:
    """The arguments to fzf: cc's look first, then `[picker]` (its `options` last, so they win)."""
    argv = [
        fzf,
        "--ansi",
        "--delimiter=\t",
        "--with-nth=1",
        "--nth=1",
        "--header-lines=1",
        f"--header={header}",
        "--header-first",
        "--layout=reverse",
        f"--height={settings.height}",
        "--border=rounded",
        "--info=inline-right",
        "--prompt=> ",
        "--pointer=▶",  # not ▌: fzf 0.5x+ draws its gutter with that
        "--no-scrollbar",
        "--color=header:dim,info:dim,prompt:cyan,pointer:cyan,hl:yellow,hl+:yellow",
        "--bind=ctrl-/:toggle-preview",
    ]
    if keys:
        argv.append(f"--expect={','.join(keys)}")
    if preview is not None and settings.preview:
        argv.extend([f"--preview={preview}", f"--preview-window={settings.preview_window}"])
    argv.extend(shlex.split(settings.options))
    return argv


def fzf_env() -> dict[str, str]:
    """This environment without the shell's fzf defaults."""
    return {k: v for k, v in clean_env().items() if k not in AMBIENT_FZF}


def run(
    listing: core.Listing,
    fzf: str,
    settings: PickerConfig,
    *,
    ccs: str,
    action: str | None = None,
    view: str | None = None,
) -> Pick | None:
    """Pick one row; `None` when cancelled.

    `ccs` is the shell command that runs this ccs (the preview calls its `_preview`). Without
    `action` this is `ccs list`'s picker (enter attaches or resumes, ctrl-x stops); with it, the
    picker answers a command's left-out session and enter does `action`.

    With `view` this is the agents view a detach (Ctrl+Z) lands on: esc goes back to the shell,
    and the cursor starts on the session `view` names (a ref, id or name; "" for none): the one
    just left.

    Raises:
        CcError: fzf itself failed (too old for these options, or a bad `[picker]` setting).
    """
    if not listing.rows:
        return None
    stop_key = action is None
    # Short: the header shares the list's side with the preview (40% of the width by default).
    keys_help = ["enter attach", "^X stop"] if stop_key else [f"enter {action}"]
    if view is not None:
        keys_help.append("esc shell")
    argv = fzf_argv(
        fzf,
        settings,
        preview=f"{ccs} _preview -- {{2}} {{3}} {{4}}",
        header=" · ".join([*keys_help, "^/ preview"]),
        keys=("ctrl-x",) if stop_key else (),
    )
    position = _position(listing, view or "")
    if position:
        argv.append(f"--bind=load:pos({position})")
    done = subprocess.run(
        argv,
        input="\n".join(lines(listing, action=action)),
        capture_output=True,
        text=True,
        timeout=3600,
        check=False,
        env=fzf_env(),
    )
    if done.returncode in FZF_NOTHING_PICKED:
        return None
    if done.returncode != 0:
        detail = " ".join(done.stderr.split()[:40]) or "no message"
        msg = f"fzf failed (exit {done.returncode}; cc needs fzf {FZF_MINIMUM}+): {detail}"
        raise core.CcError(msg)
    # With --expect, fzf prints the key pressed (empty for enter) on a line of its own first.
    key, _, chosen = done.stdout.partition("\n") if stop_key else ("", "", done.stdout)
    _, _, after = chosen.strip("\n").partition("\t")
    ref = after.partition("\t")[0]
    return Pick(key=key.strip() or "enter", ref=ref) if ref else None


def preview(ctx: core.Context, ref: str, card_field: str, rows: int) -> list[str]:
    """A live background session's screen in the preview pane (else its card).

    The screen is `ccs peek`'s render, its blank rows dropped and its bottom `rows` kept, under
    a one-line title.
    """
    card_lines = card_field.split(CARD_SEP) if card_field else [ref]
    try:
        peeked = core.peek(ctx, ref, lines=1000)
    except core.CcError:
        return card_lines
    screen = [line.rstrip() for line in peeked.rows]
    while screen and not screen[0]:
        screen.pop(0)
    while screen and not screen[-1]:
        screen.pop()
    labelled = (line.split(maxsplit=1) for line in card_lines[1:] if line.startswith(TITLE_LABELS))
    facts = " · ".join(value for _, value in labelled)
    title = f"{_BOLD}{card_lines[0]}{_RESET}  {_DIM}{facts}{_RESET}"
    return [title, "", *screen[-max(rows - 2, 1) :]]


def _position(listing: core.Listing, current: str) -> int:
    """The 1-based row of the session `current` names (its ref, id or name), else 0."""
    if not current:
        return 0
    for index, row in enumerate(listing.rows, start=1):
        s = row.session
        if current in {s.ref, s.id, s.session_id, s.name}:
            return index
    return 0
