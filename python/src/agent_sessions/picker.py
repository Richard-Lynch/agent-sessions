"""The fzf picker: `ccs list` on a terminal, and any session argument left out on the command line.

Each fzf line is the aligned, coloured row the picker shows, then hidden tab-separated fields: the
session's ref (the key a pick returns) and the preview card. fzf runs with cc's own options and
`[picker]` only: `FZF_DEFAULT_OPTS` and friends are removed from its environment, so the picker
looks the same whatever the shell sets.

The keys are modal, like vim. The picker opens in insert mode (the agents view in normal mode, so
one q or esc leaves): typing filters the list. Esc switches to normal mode, where single
characters act (fzf `unbind`/`rebind`s them, and the prompt and header change): j and k move,
i or / go back to insert mode, q (or esc, on fzf 0.46+) leaves. Every session verb has a key
(`config.PICKER_KEYS`, rebound in `[picker] keys`); a key of one character is a normal mode key,
any other works in both modes. Verbs that start a session and attach to it (fork, adopt, new) end
the picker, like enter: fzf `become`s a printf of the key and the ref, so the output reads as
`--expect`'s would. The others run in fzf (`ccs _key VERB REF`) and leave you in the picker; those
that change the listing then reload it (`ccs _lines STATE`), and `a` and the digits change what is
listed. STATE is a small JSON file the picker writes, so a reload lists the same thing again. On
fzf 0.71+ every reload tracks the session under the cursor by its ref (`--id-nth=2`,
`track-current`), so the cursor stays on it even when rows above it come or go; an older fzf keeps
the cursor's row number instead.
"""

import json
import os
import re
import shlex
import string
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from agent_sessions import core
from agent_sessions.claude import display, transcripts
from agent_sessions.claude.process import clean_env
from agent_sessions.claude.state import RECORD_KIND, TRANSCRIPT_KIND, UUID, State
from agent_sessions.claude.terminal_text import printable
from agent_sessions.config import PickerConfig
from agent_sessions.crew import identity
from agent_sessions.errors import SourceUnreadableError
from agent_sessions.registry import NO_PLACEMENT, Client

# What the shell may set for fzf; the picker never inherits it.
AMBIENT_FZF = ("FZF_DEFAULT_OPTS", "FZF_DEFAULT_OPTS_FILE", "FZF_DEFAULT_COMMAND")
# The card's lines travel in one hidden field, joined by this (a control character no name has).
CARD_SEP = "\x1f"
# The last hidden field: what the preview shows for the row.
SCREEN = "screen"
CARD = "card"
# `conversation␟ACCOUNT␟SESSION_ID`: a row with a transcript but no live screen shows its turns.
CONVERSATION = "conversation"
# fzf exits 1 when nothing matched and 130 when cancelled; anything else is fzf failing.
FZF_NOTHING_PICKED = frozenset({1, 130})
FZF_MINIMUM = "0.42"  # --info=inline-right
# --id-nth: from this fzf on, a reload keeps the cursor on the same session (field 2, its ref).
FZF_TRACKS = (0, 71)
# `transform` and `$FZF_PROMPT`: from this fzf on, esc in normal mode leaves (else only q does).
FZF_ESC_LEAVES = (0, 46)
# The prompt says the mode; esc's transform tells normal mode by it.
INSERT_PROMPT = "> "
NORMAL_PROMPT = "[N] > "
# Normal mode's own keys (`config.MODE_KEYS`): moving, back to insert mode, and leaving.
MOTIONS = {"j": "down", "k": "up"}
INSERT_KEYS = ("i", "/")
QUIT_KEY = "q"
# Esc's first action: in normal mode (told by the prompt) fzf aborts, else this does nothing.
ESC_LEAVES = f"transform([ \"$FZF_PROMPT\" = '{NORMAL_PROMPT}' ] && echo abort)"
# In normal mode every other printable key does nothing, rather than type into the search. fzf's
# bind syntax takes `,:+` as keys (`,:ignore`, `unbind(+,,,-)`); `(` and `)` go in a key list of
# their own (`_key_lists`), as a `)` would end `unbind(...)`.
IDLE_KEYS = (*string.ascii_letters, *string.digits, *string.punctuation, "space")
PARENS = frozenset("()")
# fzf's action argument delimiters: the first pair the text holds neither of wraps it.
_DELIMITERS = ("()", "[]", "{}", "<>", "~~", "!!", "@@", "##", "%%", "^^", "&&", "**", ";;", "||")
# The card lines whose values make the preview's title, above a live screen.
TITLE_LABELS = ("state ", "where ", "backend ", "attached ", "account ")
ACCOUNT_LABEL = "account"  # its value is drawn in the account's colour
# The picker's columns (`core.COLUMNS` keys), in its order. WHERE is one column for where it
# runs and where it is open (`bg → iterm`): ATTACHED's clients are drawn after its arrow. STARTED
# and AGENT stay in `--json`, MCP, `--plain` and the card; UPDATED is the newest of them and USER.
PICKER_KEYS = (
    "name",
    "state",
    "account",
    "repo",
    "where",
    "updated_s",
    "last_user_s",
)
# The time columns, dimmed. NAME and REPO take the text's whole width while the row fits. On a
# terminal too narrow for it, `SHRINK_FIRST`'s columns are cut together (the one furthest over
# its width first) down to that width, then `DROP_FIRST`'s are left out, then `SHRINK_LAST`'s
# are cut, in turn, to theirs (never below a header's width). UPDATED always stays.
TIME_KEYS = frozenset({"updated_s", "last_user_s"})
NAME_WIDTH = 28
REPO_WIDTH = 22
SHRINK_FIRST = (("repo", REPO_WIDTH), ("name", NAME_WIDTH))
DROP_FIRST = ("last_user_s",)
SHRINK_LAST = (("repo", 6), ("where", 8), ("name", 10))
# Without a known width (not a terminal), NAME and REPO are cut to these widths ("…" marks it).
WIDTHS = {"name": NAME_WIDTH, "repo": REPO_WIDTH}
# WHERE: where it runs, then (after ARROW) the terminals it is open in; a stopped session cc
# manages reads `stopped·bg` (where `resume` starts it); RC_DOWN marks a Remote Control the
# phone cannot reach. `LEGEND` says so in the help pane, and the card in words.
ARROW = " → "
STOPPED_AT = "stopped·"
EXTERNAL = " (ext)"
RC_DOWN = "⊘"
LEGEND = (
    "",
    "WHERE: where it runs → where it is open",
    "  bg            a cc background job, no terminal attached",
    "  bg → iterm    attached from iTerm (+ joins several)",
    "  tmux          cc's tmux; tmux:s:w.p a legacy pane",
    "  iterm (ext)   runs in that app, outside cc",
    "  stopped·bg    stopped; resume starts it in bg",
    f"  {RC_DOWN} bg          Remote Control down: the phone cannot reach it",
    "UPDATED: its newest start, agent reply or message",
)
# Each card label and the `Row.as_dict` field it shows (the parity test checks every one).
CARD_FIELDS = {
    "state": "state",
    "agents": "agents",
    "where": "where",
    "backend": "backend",
    "attached": "attached",
    "account": "account",
    "worktree": "worktree",
    "folder": "cwd",
    "id": "ref",
    "started": "started_at",
    "agent": "last_agent_at",
    "user": "last_user_at",
    "updated": "updated_at",
    "rc": "rc",
    "last prompt": "last",
}
# fzf's layout with cc's options, measured on fzf 0.74: its rounded border and padding take 4
# columns; the list's pointer gutter 2 beside a side preview, 3 (with the right margin) without.
FZF_FRAME = 4
GUTTER_BESIDE = 2
GUTTER_ALONE = 3
PREVIEW_SIDES = frozenset({"left", "right"})
PREVIEW_POSITIONS = PREVIEW_SIDES | {"up", "down", "top", "bottom"}
NO_BORDER = frozenset({"noborder", "border-none"})
# `--preview-window`'s alternative layout: `<80(down,40%)`, used below that many columns.
_ALTERNATIVE = re.compile(r"<(\d+)\(([^)]*)\)")
_SIZE = re.compile(r"\d+%?")

_RESET = "\x1b[0m"
_SGR = re.compile(r"\x1b\[([0-9;]*)m")  # an SGR code; its group, the parameters
_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
# STATE: a glyph, a short word, a colour (SGR).
_STATES: dict[State, tuple[str, str, str]] = {
    State.WAITING: ("▲", "wait", "1;35"),
    State.BUSY: ("◐", "busy", "33"),
    State.IDLE: ("●", "idle", "32"),
    State.SHELL: ("$", "shell", "36"),
    State.STARTING: ("◌", "start", "36"),
    State.FAILED: ("✗", "fail", "31"),
    State.DEAD: ("✗", "dead", "2;31"),
    State.STOPPED: ("○", "stop", "2"),
    State.UNKNOWN: ("?", "?", "2"),
}


# Verbs that end the picker (fzf `become`): ccs starts a session, then attaches to it.
EXIT_VERBS = ("fork", "adopt", "new")
# Verbs run inside fzf that change the listing: it is reloaded after them.
CHANGE_VERBS = ("stop", "restart", "heal", "send", "rename", "keep", "move")
# Verbs run inside fzf that only show something.
SHOW_VERBS = ("peek", "copy", "open")
# What a left-out session's picker binds: nothing that acts on a session.
SAFE_VERBS = frozenset({"peek", "copy", "reload", "help", "preview"})
DESCRIPTIONS = {
    "stop": "stop (asks first)",
    "restart": "restart: respawn (asks first)",
    "heal": "heal: reconnect Remote Control",
    "peek": "peek: the whole screen in a pager",
    "send": "send a message",
    "rename": "rename",
    "fork": "fork: a copy, then attach",
    "adopt": "adopt a session running outside cc",
    "new": "new session in the same folder",
    "copy": "copy the phone link (else the id)",
    "open": "open the folder",
    "all": "show or hide stopped sessions",
    "reload": "reload the list",
    "keep": "keepalive on or off",
    "move": "move to the other backend: tmux ↔ bg (asks first)",
    "help": "these keys",
    "preview": "hide or show the preview",
}


@dataclass(frozen=True)
class Pick:
    """What the picker returned: the key pressed (`enter`, …), the verb, and the row's session.

    A ref names one session on its account only, so `ref` and `owner` go together.
    """

    key: str
    ref: str
    verb: str = "attach"
    account: str = ""  # whose sessions the list was showing ("" for every account's)
    owner: str = ""  # the account the session is on ("" without accounts)

    def row(self, rows: Iterable[core.Row]) -> core.Row | None:
        """The one of `rows` that was picked."""
        key = (self.owner, self.ref)
        return next((r for r in rows if (r.session.account, r.session.ref) == key), None)


@dataclass(frozen=True)
class Scope:
    """What the picker lists (so a reload lists it again); whether the preview shows the keys."""

    include_all: bool = False
    account: str = ""
    pick: str = ""  # "live" or "stopped": a left-out session's picker; "" lists every session
    action: str | None = None  # what enter does in a left-out session's picker
    help: bool = False
    help_lines: tuple[str, ...] = ()
    accounts: tuple[str, ...] = ()  # 1, 2… (normal mode) show only these accounts' sessions
    caller: identity.Caller | None = None
    # (account, SGR): its colour, so the preview tints the card's account without the config
    account_sgr: tuple[tuple[str, str], ...] = ()

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self)), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Scope":
        """The scope saved at `path`; the default one when it is missing or unreadable."""
        try:
            data: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        return cls(
            include_all=data.get("include_all") is True,
            account=_text(data.get("account")),
            pick=_text(data.get("pick")),
            action=data["action"] if isinstance(data.get("action"), str) else None,
            help=data.get("help") is True,
            help_lines=_texts(data.get("help_lines")),
            accounts=_texts(data.get("accounts")),
            account_sgr=_pairs(data.get("account_sgr")),
        )


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _texts(value: object) -> tuple[str, ...]:
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()


def _pairs(value: object) -> tuple[tuple[str, str], ...]:
    """`[[a, b], …]` from JSON as (a, b) pairs of text; anything else left out."""
    pairs: list[tuple[str, str]] = []
    for pair in value if isinstance(value, list) else []:
        match _texts(pair):
            case (first, second):
                pairs.append((first, second))
            case _:
                pass
    return tuple(pairs)


def pickable(row: core.Row, *, stopped: bool) -> bool:
    """A live session cc runs (bg or tmux), or (`stopped`) one `resume` takes."""
    s = row.session
    if stopped:
        return not s.live and (s.background or s.kind in {TRANSCRIPT_KIND, RECORD_KIND})
    return live_here(row)


def live_here(row: core.Row) -> bool:
    """A live session cc runs: its screen can be shown and enter attaches to it."""
    return row.session.live and row.backend in {"bg", "tmux"}


def relist(ctx: core.Context, scope: Scope, caller: identity.Caller | None = None) -> core.Listing:
    """The listing `scope` describes: every session, or the ones a left-out session may be."""
    stopped = scope.pick == "stopped"
    listing = core.list_sessions(
        ctx,
        include_all=scope.include_all or stopped,
        account=scope.account,
        every_age=stopped,
        caller=caller,
    )
    if not scope.pick:
        return listing
    return replace(listing, rows=tuple(r for r in listing.rows if pickable(r, stopped=stopped)))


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


def _paint(text: str, sgr: str) -> str:
    """`text` drawn in an SGR colour (`2`, `1;35`…); as it is for "" or no text."""
    return f"\x1b[{sgr}m{text}{_RESET}" if sgr and text else text


# A cell's pieces: (text, SGR), joined without a separator. One place draws them, so a later
# tint (an account's colour) can be applied to a whole cell or to one piece.
Pieces = list[tuple[str, str]]


def _runs_in(row: core.Row) -> Pieces:
    """WHERE's first part: where it runs (`bg`, `tmux`, `iterm (ext)`), or `stopped·bg`."""
    if not row.session.live and row.managed and row.backend:  # where `resume` will start it
        return [(f"{STOPPED_AT}{row.backend}", "2")]
    where = short_where(row.where)
    if row.where.endswith(" (external)"):
        return [(f"{'?' if where == 'unknown' else where}{EXTERNAL}", "")]
    return [(where, "2" if where in {"bg", "tmux"} else "")]


def where_pieces(row: core.Row) -> Pieces:
    """The WHERE cell: `⊘` for Remote Control down, where it runs, `→` where it is open.

    The terminals it is open in are ATTACHED's (`iterm+tmux:cc`); `→ ?` when they cannot be read
    (a live session's only). `⊘` leads, so a narrow list that cuts the cell never cuts it off.
    """
    pieces = _runs_in(row)
    if row.session.live and (row.attached is None or row.attached):
        pieces.append((f"{ARROW}{core.attached_cell(row.attached)}", ""))
    if pieces[0][0] == "":  # runs nowhere known: no leading gap before the rest
        pieces = [(text.lstrip(), sgr) for text, sgr in pieces[1:]]
    if row.rc == "down":  # the phone cannot reach it
        pieces.insert(0, (f"{RC_DOWN} " if pieces else RC_DOWN, "31"))
    return pieces


def where_words(row: core.Row) -> str:
    """The WHERE cell in words, for the card: `runs as a cc background job; open in iterm`."""
    s = row.session
    if not s.live:
        if row.managed and row.backend:
            return f"stopped: resume starts it in {row.backend}"
        return ""
    where = short_where(row.where)
    if where == "bg":
        runs = "runs as a cc background job"
    elif where == "tmux":
        runs = "runs in cc's tmux"
    elif row.where.endswith(" (external)"):
        runs = f"runs in {row.where.removesuffix(' (external)')}, outside cc"
    elif where:
        runs = f"runs in {where}"
    else:
        return ""
    if row.attached is None:
        return f"{runs}; who is attached cannot be read"
    if row.attached:
        return f"{runs}; open in {core.attached_cell(row.attached)}"
    return f"{runs}; no terminal attached" if row.backend in {"bg", "tmux"} else runs


def _drawn_pieces(pieces: Pieces) -> tuple[str, str]:
    return "".join(text for text, _ in pieces), "".join(_paint(t, sgr) for t, sgr in pieces)


def _drawn(
    row: core.Row, column: core.Column, *, width: int | None, colours: Mapping[str, str]
) -> tuple[str, str]:
    """(plain text, how it is drawn) for one picker column: the row's field, formatted.

    Without a `width` (not a terminal) NAME and REPO are cut to `WIDTHS`; with one, `_fitted`
    cuts them only when the row does not fit. ACCOUNT is drawn in its account's colour
    (`colours`, account → SGR).
    """
    if column.key == core.ACCOUNT_KEY:
        text = column.text(row)
        return text, _paint(text, colours.get(row.session.account, ""))
    if column.key == "state":
        _, word, _ = _STATES[row.state]
        mark = "*" if row.escalation else ""
        return f"x {word}{mark}", short_state(row.state) + mark
    if column.key == "where":
        return _drawn_pieces(where_pieces(row))
    text = column.text(row)
    plain = _fit(text, WIDTHS[column.key]) if width is None and column.key in WIDTHS else text
    if column.key == "name":
        return plain, _paint(plain, "1")
    if column.key in TIME_KEYS:
        return plain, _paint(plain, "2")
    return plain, plain


def _cells(
    row: core.Row, *, account: bool, width: int | None, colours: Mapping[str, str]
) -> list[tuple[str, str]]:
    """(plain text, how it is drawn) per column, so widths come from the plain text."""
    shown = core.columns(PICKER_KEYS, account=account)
    return [_drawn(row, column, width=width, colours=colours) for column in shown]


def _when(iso: str, seconds: int | None) -> str:
    """A card's time: local, to the minute, and how long ago (`2026-12-13 09:30 (3h)`)."""
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return "-"
    return f"{moment.astimezone().strftime('%Y-%m-%d %H:%M')} ({core.format_age(seconds)})"


def _attached_line(clients: tuple[Client, ...] | None) -> str:
    """`iTerm (pid 64658), tmux:cc (pid 1234)`, `nobody`, or that it cannot tell."""
    if clients is None:
        return "? (cannot read the attach clients)"
    return ", ".join(f"{c.where} (pid {c.pid})" for c in clients) or "nobody"


def _where_lines(row: core.Row) -> list[str]:
    """The card's `where`, the WHERE cell in words under it, and `rc` when it is down."""
    lines = [f"where    {row.where}"]
    if words := where_words(row):  # an unlabelled line: the preview's title leaves it out
        lines.append(f"         {words}")
    if row.rc == "down":
        lines.append(f"rc       down ({RC_DOWN}): the phone cannot reach it; heal reconnects it")
    return lines


def card(row: core.Row, action: str | None = None) -> list[str]:
    """The preview for a session whose screen cannot be shown: what it is and what enter does.

    `action` is what enter does when the picker answers a command (`stop it`, `peek`…); without
    it, enter attaches or resumes, as in `ccs list`. Every labelled line shows a row field
    (`CARD_FIELDS`).
    """
    s = row.session
    lines = [
        f"{s.name or '(unnamed)'}",
        f"state    {row.state.value}",
        *_where_lines(row),
    ]
    if row.agents:
        lines.append(f"agents   {row.agents} running")
    if row.backend:
        lines.append(f"backend  {row.backend}")
    lines.append(f"attached {_attached_line(row.attached)}")
    if s.account:
        lines.append(f"account  {s.account}")
    lines.extend([f"{'worktree' if row.worktree else 'folder  '} {s.cwd}", f"id       {s.ref}"])
    if row.escalation:
        lines.extend(["", f"request: {row.escalation}"])
    lines.extend(
        [
            f"started  {_when(row.started_at, row.age_s)}",
            f"agent    {_when(row.last_agent_at, row.last_agent_s)}",
            f"user     {_when(row.last_user_at, row.last_user_s)}",
            f"updated  {_when(row.updated_at, row.updated_s)}",
        ]
    )
    if row.last:
        lines.extend(["", f"last prompt: {row.last}"])
    lines.append("")
    if action is not None:
        lines.append(f"enter: {action}")
    elif s.live and row.backend == "tmux":
        lines.append(
            "enter: attach (Ctrl+Z or prefix+d leaves; Shift+Ctrl+Z or Ctrl+\\ opens view)"
        )
    elif s.background and s.live:
        lines.append("enter: attach (Ctrl+Z leaves; then `ccs` opens the view)")
    elif s.background or s.kind in {TRANSCRIPT_KIND, RECORD_KIND}:
        lines.append("enter: resume it, then attach")
    else:
        where = short_where(row.where) or "an unknown place"
        lines.append(f"it runs in {where}, outside cc: attach there, or `ccs adopt` it")
    return lines


MAX_CREW_INDENT = 5


def _crew_cells(
    listing: core.Listing,
    *,
    account: bool,
    width: int | None = None,
    colours: Mapping[str, str] | None = None,
) -> tuple[list[core.Row], list[list[tuple[str, str]]]]:
    rows = list(listing.rows)
    by_id = {row.session.session_id: i for i, row in enumerate(rows) if row.managed}
    parents: dict[int, int] = {}
    for i, row in enumerate(rows):
        parent = row.crew.get("parent") if row.crew else None
        if isinstance(parent, str) and parent in by_id:
            parents[i] = by_id[parent]
    children: dict[int, list[int]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    ordered_indices: list[int] = []
    seen: set[int] = set()
    for i in range(len(rows)):
        root = i
        ancestors: set[int] = set()
        while root in parents and root not in ancestors:
            ancestors.add(root)
            root = parents[root]
        stack = [root]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            ordered_indices.append(current)
            stack.extend(reversed(children.get(current, [])))
    ordered = [rows[i] for i in ordered_indices]
    return ordered, _crew_indent(
        rows, ordered_indices, parents, account=account, width=width, colours=colours or {}
    )


def _crew_indent(
    rows: list[core.Row],
    ordered_indices: list[int],
    parents: dict[int, int],
    *,
    account: bool,
    width: int | None,
    colours: Mapping[str, str],
) -> list[list[tuple[str, str]]]:
    table = []
    for i in ordered_indices:
        cells = _cells(rows[i], account=account, width=width, colours=colours)
        depth = 0
        current = i
        visited = {i}
        while current in parents and parents[current] not in visited and depth < MAX_CREW_INDENT:
            current = parents[current]
            visited.add(current)
            depth += 1
        if depth:
            plain, shown = cells[0]
            cells[0] = ("  " * depth + plain, "  " * depth + shown)
        table.append(cells)
    return table


def terminal_columns() -> int | None:
    """The terminal's width; None: unknown.

    In a reload it is fzf's `FZF_COLUMNS` (the width inside fzf's frame) plus the frame.
    """
    value = clean_env().get("FZF_COLUMNS", "")
    if value.isdigit():
        return int(value) + FZF_FRAME
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            return os.get_terminal_size(stream.fileno()).columns
        except (OSError, ValueError):
            continue
    return None


def _preview_parts(text: str) -> list[str]:
    return [part for part in re.split(r"[,:]", text) if part]


def _preview_columns(parts: list[str], inner: int) -> int:
    """How many of fzf's `inner` columns a preview takes beside the list, its border included.

    0 when it is above, below or hidden. A percentage is of `inner` and holds a one-sided border
    (`border-left`); fzf's default all-round border takes one column more, and a fixed size is
    the text's width, its border added.
    """
    position = next((p for p in reversed(parts) if p in PREVIEW_POSITIONS), "right")
    if position not in PREVIEW_SIDES or "hidden" in parts:
        return 0
    size = next((p for p in reversed(parts) if _SIZE.fullmatch(p)), "50%")
    styles = [p for p in parts if p.startswith("border") or p == "noborder"]
    style = styles[-1] if styles else "border-rounded"
    one_sided = style in NO_BORDER or style.removeprefix("border-") in PREVIEW_SIDES
    if size.endswith("%"):
        return inner * int(size[:-1]) // 100 + (0 if one_sided else 1)
    return int(size) + (0 if style in NO_BORDER else 1 if one_sided else 2)


def list_width(settings: PickerConfig, columns: int | None) -> int | None:
    """How wide fzf's list text is in `columns`: less a side preview, and fzf's frame.

    Reads `--preview-window` in either form (`right,60%` or `right:60%`), with its alternative
    layout (`right,60%,<100(down,40%)`) taken when the preview would be narrower than its limit.
    """
    if columns is None:
        return None
    inner = columns - FZF_FRAME
    preview = 0
    if settings.preview:
        spec = settings.preview_window
        parts = _preview_parts(_ALTERNATIVE.sub("", spec))
        preview = _preview_columns(parts, inner)
        for limit, alternative in _ALTERNATIVE.findall(spec):
            if 0 < preview < int(limit):  # a threshold on a side preview's width
                preview = _preview_columns(parts + _preview_parts(alternative), inner)
                break
    return max(0, inner - preview - (GUTTER_BESIDE if preview else GUTTER_ALONE))


def _widths(titles: list[str], table: list[list[tuple[str, str]]]) -> list[int]:
    return [
        max([len(title), *(len(cells[i][0]) for cells in table)]) for i, title in enumerate(titles)
    ]


def _row_width(widths: list[int]) -> int:
    return sum(widths) + 2 * (len(widths) - 1)


def _pieces_of(shown: str) -> Pieces:
    """A drawn cell's pieces again: each run of text, with the SGR it is drawn in."""
    pieces: Pieces = []
    sgr, at = "", 0
    for match in _SGR.finditer(shown):
        if match.start() > at:
            pieces.append((shown[at : match.start()], sgr))
        sgr = "" if match.group(1) in {"", "0"} else match.group(1)
        at = match.end()
    if at < len(shown):
        pieces.append((shown[at:], sgr))
    return pieces


def _cut_pieces(pieces: Pieces, width: int) -> Pieces:
    """`pieces` cut to `width` characters, the last one `…` in the colour of what it stands for."""
    out: Pieces = []
    room = width - 1
    for text, sgr in pieces:
        if len(text) <= room:
            out.append((text, sgr))
            room -= len(text)
            continue
        out.append((text[:room] + "…", sgr))
        break
    return out


def _cut(cell: tuple[str, str], width: int) -> tuple[str, str]:
    """A cell cut to `width`, its drawing too: the plain text is cut, each piece keeps its colour.

    A cell drawn as other text than its plain text (STATE's glyph) is drawn plain when cut.
    """
    plain, shown = cell
    if len(plain) <= width:
        return cell
    pieces = _pieces_of(shown)
    if "".join(text for text, _ in pieces) != plain:
        cut = _fit(plain, width)
        return cut, cut
    return _drawn_pieces(_cut_pieces(pieces, width))


def _fitted(
    keys: list[str], titles: list[str], table: list[list[tuple[str, str]]], width: int | None
) -> tuple[list[str], list[list[tuple[str, str]]]]:
    """(titles, table) to draw in `width`.

    `SHRINK_FIRST` cut together, then `DROP_FIRST` left out, then `SHRINK_LAST` cut in turn:
    each only while the row is still wider than `width`.
    """
    if width is None:
        return titles, table
    table = _shared(keys, titles, table, width, dict(SHRINK_FIRST))
    widths = _widths(titles, table)
    for key in DROP_FIRST:
        if _row_width(widths) <= width or key not in keys:
            continue
        i = keys.index(key)
        keys, titles = keys[:i] + keys[i + 1 :], titles[:i] + titles[i + 1 :]
        table = [cells[:i] + cells[i + 1 :] for cells in table]
        widths = widths[:i] + widths[i + 1 :]
    return titles, _shrunk(keys, titles, table, width, SHRINK_LAST)


def _shared(
    keys: list[str],
    titles: list[str],
    table: list[list[tuple[str, str]]],
    width: int,
    floors: dict[str, int],
) -> list[list[tuple[str, str]]]:
    """`table` with `floors`' columns cut together, while the row is over `width`.

    Each step cuts the column furthest over its floor (or its header's width), so one long NAME
    gives way before a fair REPO does; none goes below its floor.
    """
    widths = _widths(titles, table)
    floor = {
        keys.index(key): max(smallest, len(titles[keys.index(key)]))
        for key, smallest in floors.items()
        if key in keys
    }
    target = {i: widths[i] for i in floor}
    for _ in range(max(0, _row_width(widths) - width)):
        i = max(target, key=lambda i: target[i] - floor[i], default=None)
        if i is None or target[i] <= floor[i]:
            break
        target[i] -= 1
    for i, cut in target.items():
        if cut < widths[i]:
            table = [[*cells[:i], _cut(cells[i], cut), *cells[i + 1 :]] for cells in table]
    return table


def _shrunk(
    keys: list[str],
    titles: list[str],
    table: list[list[tuple[str, str]]],
    width: int,
    steps: tuple[tuple[str, int], ...],
) -> list[list[tuple[str, str]]]:
    """`table` with each of `steps`' columns cut, in turn, to its width, while the row is over."""
    widths = _widths(titles, table)
    for key, smallest in steps:
        over = _row_width(widths) - width
        if over <= 0 or key not in keys:
            continue
        i = keys.index(key)
        target = max(smallest, len(titles[i].removeprefix("x ")), widths[i] - over)
        if target < widths[i]:
            table = [[*cells[:i], _cut(cells[i], target), *cells[i + 1 :]] for cells in table]
            widths = _widths(titles, table)
    return table


def _fzf_line(*fields: str) -> str:
    """One fzf line: a tab or a line break inside a field (a folder may hold one) is a space."""
    return "\t".join(re.sub(r"[\t\n\r]", " ", field) for field in fields)


def lines(
    listing: core.Listing,
    now: float | None = None,
    action: str | None = None,
    width: int | None = None,
    colours: Mapping[str, str] | None = None,
) -> list[str]:
    """The column header, then one fzf line per row.

    Its fields: the drawn row, the ref, the card, what to preview, and the session's account (a
    ref names one session only with it).

    ACCOUNT is drawn in each account's colour from `colours` (account → SGR, as
    `PickerConfig.account_sgr` gives it); an account not in it, or no `colours`, is uncoloured.

    What to preview is `screen` for a live background session (the preview shows its screen),
    `conversation␟ACCOUNT␟ID` for any other with a conversation id (its transcript's last turns)
    and `card` for the rest (the card); only a screen asks claude. NAME and REPO take their
    whole text when `width` holds the row; when it does not, they are cut (the longer first)
    to 22 and 28, then USER is left out, then REPO, WHERE and NAME are cut further (`_fitted`).
    Without a `width` NAME and REPO are cut to 28 and 22. The ages are as of the listing's
    read, or of `now` when given.
    """
    listing = core.aged(listing, now)
    account = listing.account_column
    # STATE's cells start with a glyph: "x " makes its header as wide, and is not shown.
    every = core.columns(PICKER_KEYS, account=account)
    titles = [f"x {c.header}" if c.key == "state" else c.header for c in every]
    ordered, table = _crew_cells(listing, account=account, width=width, colours=colours)
    titles, table = _fitted([c.key for c in every], titles, table, width)
    widths = _widths(titles, table)
    header = "  ".join(
        title.removeprefix("x ").ljust(widths[i]) for i, title in enumerate(titles)
    ).rstrip()
    out = [_fzf_line(f"{_DIM}{header}{_RESET}", "", "", "", "")]
    for row, cells in zip(ordered, table, strict=True):
        drawn = "  ".join(
            shown + " " * (widths[i] - len(plain)) for i, (plain, shown) in enumerate(cells)
        ).rstrip()
        s = row.session
        shown = CARD_SEP.join(card(row, action))
        out.append(_fzf_line(drawn, s.ref, shown, preview_kind(row), s.account))
    return out


def show_key(key: str) -> str:
    """`ctrl-x` as `^X`, the way terminals write it; any other key as it is."""
    rest = key.removeprefix("ctrl-")
    return f"^{rest.upper()}" if rest != key and len(rest) == 1 else key


def normal_only(key: str) -> bool:
    """A key of one character acts in normal mode only: in insert mode it types."""
    return len(key) == 1


@dataclass(frozen=True)
class Keys:
    """The picker's key bindings, both modes': fzf's `--bind`s, the help and each mode's header."""

    binds: tuple[str, ...]
    verbs: dict[str, str]  # key → verb, for the keys that end the picker
    help: tuple[str, ...]  # one line per key, for the help pane; the opening mode's first
    header: str  # the opening mode's: insert mode's, or normal mode's (the agents view)
    normal_header: str
    prompt: str = INSERT_PROMPT  # the opening mode's; esc's transform tells the mode by it


def keys(
    settings: PickerConfig, ccs: str, state: Path, *, action: str | None, view: bool, accounts: int
) -> Keys:
    """Every binding for `ccs list` (or the agents view, `view`), or (`action`) a left-out session.

    `ccs` is the shell command for this ccs, `state` the scope file a reload reads, and
    `accounts` how many accounts 1… choose between (none below two). Esc in normal mode leaves,
    as q does: that needs fzf 0.46+ (`esc_stays` makes an older fzf's bindings). The agents view
    opens in normal mode, where you act or leave rather than search: one q or esc leaves it.
    """
    bound = {verb: key for verb, key in settings.key_map().items() if key}
    if action is not None:
        bound = {verb: key for verb, key in bound.items() if verb in SAFE_VERBS}
    binds = [
        _exit_bind(key) if verb in EXIT_VERBS else _bind(verb, key, ccs, state)
        for verb, key in bound.items()
    ]
    binds.extend(f"{key}:{motion}" for key, motion in MOTIONS.items())
    binds.append(f"{QUIT_KEY}:abort")
    digits = action is None and accounts > 1
    if digits:
        relist = f"{ccs} {shlex.join(['_lines', str(state)])}"
        binds.extend(f"{n}:reload({relist} --account {n})" for n in range(10))
    acting = {b.partition(":")[0] for b in binds if normal_only(b.partition(":")[0])}
    acting.update(INSERT_KEYS)
    binds.extend(f"{key}:ignore" for key in IDLE_KEYS if key not in acting)
    normal = sorted({*acting, *IDLE_KEYS})
    leave = "back to the shell" if view else "cancel" if action else "quit"
    header = f"type to search · enter {action or 'attach'} · esc keys"
    normal_header = _normal_header(bound, action, leave, help_pane=settings.preview)
    unbind, rebind = _key_lists("unbind", normal), _key_lists("rebind", normal)
    to_insert = f"{unbind}+change-prompt({INSERT_PROMPT})+{_arg('change-header', header)}"
    to_normal = f"{rebind}+change-prompt({NORMAL_PROMPT})+{_arg('change-header', normal_header)}"
    # fzf runs the transform first: in normal mode it says abort, else nothing.
    to_normal = f"{ESC_LEAVES}+{to_normal}"
    if not view:  # fzf starts with every key bound: insert mode unbinds normal mode's
        binds.append(f"start:{unbind}")
    binds.extend([f"esc:{to_normal}", *(f"{k}:{to_insert}" for k in INSERT_KEYS)])

    enter = action or "attach (a stopped session: resume it)"
    both = {verb: key for verb, key in bound.items() if not normal_only(key)}
    insert_help = [
        f'insert mode: typing searches (prompt "{INSERT_PROMPT.strip()}")',
        f"{'enter':<11} {enter}",
        *(f"{show_key(key):<11} {DESCRIPTIONS[verb]}" for verb, key in both.items()),
        f"{'esc':<11} normal mode",
    ]
    normal_help = [
        f'normal mode: single keys act (prompt "{NORMAL_PROMPT.strip()}")',
        f"{'j / k':<11} down / up",
        f"{'enter':<11} {enter}",
        *(f"{show_key(key):<11} {DESCRIPTIONS[verb]}" for verb, key in bound.items()),
        *([f"{'1…9':<11} only account 1, 2… (0: every account)"] if digits else []),
        f"{'i or /':<11} {'insert mode' if view else 'back to insert mode'} (search)",
        f"{'q or esc':<11} {leave}",
    ]
    return Keys(
        binds=tuple(binds),
        verbs={key: verb for verb, key in bound.items() if verb in EXIT_VERBS},
        help=tuple(normal_help + insert_help if view else insert_help + normal_help),
        header=normal_header if view else header,
        normal_header=normal_header,
        prompt=NORMAL_PROMPT if view else INSERT_PROMPT,
    )


def _normal_header(
    bound: dict[str, str], action: str | None, leave: str, *, help_pane: bool
) -> str:
    """Normal mode's header: enter, stop, the help key and leaving; every key without a preview."""
    short = [f"enter {action or 'attach'}"]
    if "stop" in bound:
        short.append(f"{show_key(bound['stop'])} stop")
    if "help" in bound and help_pane:
        # The header shares the list's side with the preview: the rest is behind the help key.
        short.append(f"{show_key(bound['help'])} keys")
    else:  # no pane to show the help in: every key in the header, which has the whole width
        short.append("j/k move")
        short.extend(f"{show_key(key)} {verb}" for verb, key in bound.items() if verb != "stop")
    short.extend(["/ search", f"{QUIT_KEY} {leave.removeprefix('back to the ')}"])
    return " · ".join(short)


def esc_stays(bindings: Keys) -> Keys:
    """`bindings` for an fzf older than 0.46 (no `transform`): esc in normal mode stays there."""
    return replace(
        bindings,
        binds=tuple(b.replace(f"{ESC_LEAVES}+", "", 1) for b in bindings.binds),
        help=tuple(
            line.replace(f"{'q or esc':<11}", f"{QUIT_KEY:<11}", 1) for line in bindings.help
        ),
    )


def _arg(action: str, text: str) -> str:
    """`action(text)`, between the first pair of fzf's delimiters that `text` holds neither of."""
    for pair in _DELIMITERS:
        if pair[0] not in text and pair[1] not in text:
            return f"{action}{pair[0]}{text}{pair[1]}"
    msg = f"no fzf delimiter fits {text!r}"
    raise ValueError(msg)


def _key_lists(action: str, keys: list[str]) -> str:
    """`unbind(a,b,…)` for `keys`, then `+unbind[(,)]` for any parenthesis among them."""
    plain = [key for key in keys if key not in PARENS]
    parens = [key for key in keys if key in PARENS]
    out = f"{action}({','.join(plain)})"
    return f"{out}+{action}[{','.join(parens)}]" if parens else out


def _exit_bind(key: str) -> str:
    """The `--bind` for a key that ends the picker: fzf prints the key, then the row's session.

    That is a row with only its ref and account fields (`picked_fields` reads either).

    That is what `--expect` prints, but `--expect` keys cannot be unbound in insert mode.
    """
    return f"{key}:become(printf '%s\\n\\t%s\\t\\t\\t%s\\n' {shlex.quote(key)} {{2}} {{5}})"


def _bind(verb: str, key: str, ccs: str, state: Path) -> str:
    """The `--bind` for a verb that keeps the picker open."""
    relist = f"{ccs} {shlex.join(['_lines', str(state)])}"
    run = f"execute({ccs} _key {verb} -- {{2}} {{5}})"
    if verb in CHANGE_VERBS:
        return f"{key}:{run}+reload({relist})"
    if verb in SHOW_VERBS:
        return f"{key}:{run}"
    actions = {
        "reload": f"reload({relist})",
        "all": f"reload({relist} --all)",
        "help": f"execute-silent({ccs} {shlex.join(['_help', str(state)])})+refresh-preview",
        "preview": "toggle-preview",
    }
    return f"{key}:{actions[verb]}"


def tracked(binds: tuple[str, ...]) -> tuple[str, ...]:
    """`binds`, each one that reloads first tracking the session under the cursor (fzf 0.71+).

    With `--id-nth=2,5`, fzf then finds that session by its ref and account in the new list, so
    the cursor stays on it even when rows above it come or go. The tracking is one-off: moving
    ends it.
    """
    return tuple(
        bind.replace(":", ":track-current+", 1) if "reload(" in bind else bind for bind in binds
    )


def fzf_argv(
    fzf: str,
    settings: PickerConfig,
    *,
    preview: str | None,
    header: str,
    binds: tuple[str, ...] = (),
    prompt: str = INSERT_PROMPT,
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
        f"--prompt={prompt}",
        "--pointer=▶",  # not ▌: fzf 0.5x+ draws its gutter with that
        "--no-scrollbar",
        "--color=header:dim,info:dim,prompt:cyan,pointer:cyan,hl:yellow,hl+:yellow",
        *(f"--bind={bind}" for bind in binds),
    ]
    if preview is not None and settings.preview:
        argv.extend([f"--preview={preview}", f"--preview-window={settings.preview_window}"])
    argv.extend(shlex.split(settings.options))
    return argv


def fzf_env() -> dict[str, str]:
    """This environment without the shell's fzf defaults."""
    return {k: v for k, v in clean_env().items() if k not in AMBIENT_FZF}


def fzf_version(fzf: str) -> tuple[int, int]:
    """Fzf's (major, minor), from `fzf --version` (`0.74.2 (Homebrew)`); (0, 0) when unsure."""
    try:
        done = subprocess.run(
            [fzf, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=fzf_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return (0, 0)
    found = re.match(r"\s*(\d+)\.(\d+)", done.stdout)
    return (int(found[1]), int(found[2])) if found else (0, 0)


def run(
    listing: core.Listing,
    fzf: str,
    settings: PickerConfig,
    *,
    ccs: str,
    action: str | None = None,
    view: str | None = None,
) -> Pick | None:
    """0.4's call: `pick` over every session (or, with `action`, a left-out session's)."""
    left = None if view is None else core.AttachTarget([], None, view)
    return pick(listing, fzf, settings, ccs=ccs, view=left, scope=Scope(action=action))


def pick(
    listing: core.Listing,
    fzf: str,
    settings: PickerConfig,
    *,
    ccs: str,
    scope: Scope,
    view: core.AttachTarget | None = None,
) -> Pick | None:
    """Pick one row; `None` when cancelled.

    `ccs` is the shell command that runs this ccs (the preview calls its `_preview`, the keys its
    `_key`). `scope` is what `listing` holds, so a reload lists the same. Without its `action`
    this is `ccs list`'s picker: enter attaches or resumes, and every session verb has a key;
    with it, the picker answers a command's left-out session, enter does `action`, and only keys
    that act on no session work.

    With `view` this is the agents view a tmux session's Shift+Ctrl+Z (or Ctrl+Backslash) opens:
    it opens in normal mode, so one q or esc (q only, before fzf 0.46) goes back to the shell,
    and the cursor starts on the session just left, the one `view` attached to (its ref; ""
    for none).

    Raises:
        CcError: fzf itself failed (too old for these options, or a bad `[picker]` setting).
    """
    if not listing.rows:
        return None
    action = scope.action
    version = fzf_version(fzf)
    track = version >= FZF_TRACKS
    width = list_width(settings, terminal_columns())
    with tempfile.TemporaryDirectory(prefix="ccs-picker-") as folder:
        state = Path(folder) / "scope.json"
        bindings = keys(
            settings,
            ccs,
            state,
            action=action,
            view=view is not None,
            accounts=len(scope.accounts),
        )
        if version < FZF_ESC_LEAVES:
            bindings = esc_stays(bindings)
        colours = settings.account_sgr()
        replace(
            scope,
            help_lines=bindings.help + LEGEND,
            caller=None,
            account_sgr=tuple(colours.items()),
        ).save(state)
        quoted = shlex.quote(str(state))
        argv = fzf_argv(
            fzf,
            settings,
            preview=f"{ccs} _preview --state {quoted} -- {{2}} {{3}} {{4}} {{5}}",
            header=bindings.header,
            prompt=bindings.prompt,
            binds=tracked(bindings.binds) if track else bindings.binds,
        )
        if track:  # a row is its ref and account, so a tracked reload finds the session again
            argv.append("--id-nth=2,5")
        position = _position(listing, view.ref, view.account) if view else 0
        if position:  # once: a reload must not move the cursor back
            argv.append(f"--bind=load:pos({position})+unbind(load)")
        env = fzf_env()
        if scope.caller and scope.caller.uuid:
            env["CLAUDE_CODE_SESSION_ID"] = scope.caller.uuid
        done = subprocess.run(
            argv,
            input="\n".join(lines(listing, action=action, width=width, colours=colours)),
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
            env=env,
        )
        shown = Scope.load(state).account  # 1, 2… may have changed it
    if done.returncode in FZF_NOTHING_PICKED:
        return None
    if done.returncode != 0:
        detail = " ".join(done.stderr.split()[:40]) or "no message"
        msg = f"fzf failed (exit {done.returncode}; cc needs fzf {FZF_MINIMUM}+): {detail}"
        raise core.CcError(msg)
    key, ref, owner = picked_fields(done.stdout)
    verb = bindings.verbs.get(key, "attach")
    return Pick(key=key, ref=ref, verb=verb, account=shown, owner=owner) if ref else None


def picked_fields(output: str) -> tuple[str, str, str]:
    """The key, and the session's ref and account, from fzf's output.

    That is a row (enter), or a key line then a row.

    A key that ends the picker prints its name on a line of its own first (`_exit_bind`), as
    `--expect` would; a row always holds a tab, a key line never does.
    """
    first, _, rest = output.partition("\n")
    key, chosen = ("enter", first) if "\t" in first else (first.strip() or "enter", rest)
    _, ref, _, _, owner = [*chosen.strip("\n").split("\t"), "", "", "", ""][:5]
    return key, ref, owner


def toggle_help(state: Path) -> None:
    """The help key: the preview shows the keys, or the session again."""
    scope = Scope.load(state)
    replace(scope, help=not scope.help).save(state)


def rescope(state: Path, *, toggle_all: bool = False, account: int | None = None) -> Scope:
    """`a` (`toggle_all`) and 1… (`account`, 0 for every account) change what is listed."""
    scope = Scope.load(state)
    if toggle_all:
        scope = replace(scope, include_all=not scope.include_all)
    if account is not None:
        names = ("", *scope.accounts)
        scope = replace(scope, account=names[account] if account < len(names) else scope.account)
    scope.save(state)
    return scope


def preview_kind(row: core.Row) -> str:
    """The row's last field: what its preview shows (`lines`)."""
    if live_here(row):
        return SCREEN
    s = row.session
    if s.session_id and UUID.match(s.session_id):
        return CARD_SEP.join([CONVERSATION, s.account, s.session_id])
    return CARD


def _card_lines(card_field: str, ref: str) -> list[str]:
    """The card's lines from its fzf field, each made printable (a name may hold escapes)."""
    return [printable(line) for line in (card_field.split(CARD_SEP) if card_field else [ref])]


def card_preview(
    card_field: str, ref: str, columns: int, colours: Mapping[str, str] | None = None
) -> list[str]:
    """The card, each line wrapped to the pane's `columns` (a value continues under itself).

    Its `account` line's value is drawn in the account's colour (`colours`, account → SGR).
    """
    wrapped = display.wrap_card(_card_lines(card_field, ref), columns)
    return [_tinted_account(line, colours or {}) for line in wrapped]


def _tinted_account(line: str, colours: Mapping[str, str]) -> str:
    """A card's `account  NAME` line with NAME in its colour; any other line as it is."""
    label, _, value = line.partition(" ")
    if label != ACCOUNT_LABEL or not value.strip():
        return line
    name = value.strip()
    at = line.rfind(name)
    return line[:at] + _paint(name, colours.get(name, "")) + line[at + len(name) :]


def _title(card_lines: list[str], columns: int, colours: Mapping[str, str] | None = None) -> str:
    """The preview's one-line title: the name in bold, then the card's main facts dimmed.

    The account, the last fact, is drawn in its colour (`colours`) when it is shown whole.
    """
    labelled = [line.split(maxsplit=1) for line in card_lines[1:] if line.startswith(TITLE_LABELS)]
    facts = " · ".join(value for _, value in labelled)
    name = display.crop(card_lines[0], columns)
    room = columns - display.width(name) - 2
    if not facts or room <= 1:
        return f"{_BOLD}{name}{_RESET}"
    cropped = display.crop(facts, room)
    last_label, last_value = labelled[-1]
    account = last_value if last_label == ACCOUNT_LABEL else ""  # only the last fact is tinted
    sgr = (colours or {}).get(account, "")
    if sgr and cropped.endswith(account):
        head = cropped.removesuffix(account)
        return f"{_BOLD}{name}{_RESET}  {_DIM}{head}{_RESET}{_paint(account, sgr)}"
    return f"{_BOLD}{name}{_RESET}  {_DIM}{cropped}{_RESET}"


def preview(
    ctx: core.Context,
    ref: str,
    card_field: str,
    rows: int,
    columns: int = 80,
    colours: Mapping[str, str] | None = None,
) -> list[str]:
    """A live background session's screen in the preview pane (else its card).

    The screen is `ccs peek`'s render drawn by `display.pane` (Claude Code's boilerplate left
    out, a permission prompt on top, its colours kept, wrapped to `columns`) under a one-line
    title, its bottom rows filling `rows`.
    """
    card_lines = _card_lines(card_field, ref)
    try:
        peeked = core.peek(ctx, ref, lines=1000)
    except core.CcError:
        return card_preview(card_field, ref, columns, colours)
    room = max(rows - 2, 1)
    if peeked.rendered is not None:
        shown = display.pane(peeked.rendered, columns=columns, lines=room)
    else:  # a Peek made without its screen: its rows, wrapped
        plain = [printable(line).rstrip() for line in peeked.rows]
        shown = [part for line in plain if line for part in display.wrap(line, columns)][-room:]
    return [_title(card_lines, columns, colours), "", *shown]


def _projects_dir(ctx: core.Context, account: str) -> Path:
    """Where the account's Claude keeps its transcripts (the default one's without accounts)."""
    try:
        found = ctx.account(account) if account else None
    except core.CcError:  # an account since removed from the config: the default folder
        found = None
    return ctx.lister(found).projects_dir if found is not None else ctx.paths.projects_dir


def conversation_preview(
    ctx: core.Context,
    card_field: str,
    shows: str,
    rows: int,
    columns: int = 80,
    colours: Mapping[str, str] | None = None,
) -> list[str]:
    """A session with no live screen: its transcript's last turns under the title and `enter:`.

    `shows` is the row's `conversation␟ACCOUNT␟ID` field. The card shows instead when the id is
    not a conversation's, or its transcript is missing, unreadable or has no turns yet.
    """
    _, account, session_id = [*shows.split(CARD_SEP), "", ""][:3]
    card_lines = _card_lines(card_field, session_id)
    fallback = card_preview(card_field, session_id, columns, colours)
    if not UUID.match(session_id):
        return fallback
    projects = _projects_dir(ctx, account)
    cwd = next((line.split(maxsplit=1)[1] for line in card_lines if _is_folder(line)), "")
    try:
        path = transcripts.transcript_path(projects, session_id, cwd)
    except SourceUnreadableError:
        return fallback  # the card still shows; the folder's error is `ccs ls`'s to report
    turns = transcripts.conversation(path) if path is not None else []
    if not turns:
        return fallback
    head = [_title(card_lines, columns, colours)]
    enter = next((line for line in card_lines if line.startswith(("enter:", "it runs in"))), "")
    if enter:
        head.extend(f"{_DIM}{row}{_RESET}" for row in display.wrap(enter, columns, indent=2))
    head.append("")
    body = display.conversation(turns, columns=columns, lines=max(rows - len(head), 1))
    return [*head, *body]


def _is_folder(line: str) -> bool:
    return line.startswith(("folder ", "worktree ")) and len(line.split(maxsplit=1)) > 1


def _position(listing: core.Listing, current: str, account: str = "") -> int:
    """The 1-based row of the session `current` names (its ref, id or name), else 0.

    With `account`, only a row on it.
    """
    if not current:
        return 0
    for index, row in enumerate(_crew_cells(listing, account=listing.account_column)[0], start=1):
        s = row.session
        if account in {"", s.account} and current in {s.ref, s.id, s.session_id, s.name}:
            return index
    return 0
