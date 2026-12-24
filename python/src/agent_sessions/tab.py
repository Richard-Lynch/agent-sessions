"""What a Tab press needs, and the small file that lets the next one skip the listing.

Completion lists every account (`claude agents`, one process each) and then starts nothing else.
After a listing it saves what it shows (name, id, pid, state, account, folder label: nothing the
list does not print) under `~/.cache/cc/completion.json`, mode 0600, written atomically. A Tab
within `FRESH` seconds of that, with no change ccs itself made since, answers from the file.
Only completion reads it: a command that shows state or acts on a session always reads the real
sources. A file that is missing, old, damaged, too big, a link, foreign-owned or readable by
others is not used and nothing says so: the listing runs as it always did.

The console script starts here (`entry`), so a Tab that the file can answer never imports the CLI.
Stdlib and `claude.state` only; the candidates are built from entries by one function for both the
file and a fresh listing, so the two cannot differ.
"""

import contextlib
import json
import os
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.ages import age
from agent_sessions.claude.state import SORT_ORDER, State

FRESH = 10.0  # seconds a saved list answers a Tab
MAX_BYTES = 512 * 1024
_FIELDS = 10  # an entry's columns in the file
VERSION = 1
LIVE, RESUMABLE, ADOPTABLE = "live", "resumable", "adoptable"
RESUMABLE_STATES = frozenset({State.STOPPED, State.FAILED, State.DEAD})
RECORD_KIND = "record"  # claude.state.RECORD_KIND, spelled out to keep the import list short

Candidate = tuple[str, str]  # (value, description): zsh shows `value -- description`

# What may reach a shell's completion text. A name, a folder, a label or a saved entry is whatever
# its author typed, and zsh evaluates what it is handed (twice, in `_arguments`), so only letters
# and digits of any language, spaces and this punctuation get through: no backslash, quote, `$`,
# backtick, bracket, `;`, `&`, `|`, `<`, `>`, `*`, `!`, newline or any other control or
# invisible character. (A colon is escaped by the renderer, as before.)
_PUNCTUATION = frozenset(" ._-+,@/·()=:#%~?")


def is_plain(text: str) -> bool:
    """Whether `text` is plain.

    Only what `_PUNCTUATION` and letters and digits allow, and no space that zsh would fold away
    (a leading, a trailing or a doubled one), so what the shell inserts is the text offered.
    """
    return (
        all(char.isalnum() or char in _PUNCTUATION for char in text)
        and text == text.strip(" ")
        and "  " not in text
    )


def plain(text: str) -> str:
    """`text` with every character it may not carry shown as `?`, spaces folded (a description)."""
    shown = "".join(char if char.isalnum() or char in _PUNCTUATION else "?" for char in text)
    return " ".join(part for part in shown.split(" ") if part)


def safe(found: list[Candidate]) -> list[Candidate]:
    """`found` fit for a shell: a value that is not plain is left out, a description is cleaned.

    Every list of completions ccs gives passes through here, whatever produced it.
    """
    return [(value, plain(help_)) for value, help_ in found if value and is_plain(value)]


@dataclass(frozen=True)
class Entry:
    """One session as completion needs it."""

    kind: str  # "background" | "interactive" | "record" | ...
    live: bool
    state: str  # `State` value
    name: str
    id: str
    pid: int | None
    account: str
    label: str  # the folder's name (`worktrees.repo_label`)
    started_ms: int | None
    ours: bool  # cc manages its conversation

    def sort_key(self) -> tuple[int, int]:
        return (SORT_ORDER[State(self.state)], -(self.started_ms or 0))

    def completes(self, kind: str) -> bool:
        if kind == LIVE:
            return self.live and (
                self.kind == "background" or (self.kind == "interactive" and self.ours)
            )
        if kind == RESUMABLE:
            stopped = State(self.state) in RESUMABLE_STATES
            return stopped and self.kind in {"background", RECORD_KIND}
        return self.kind == "interactive" and self.live and not self.ours

    def detail(self, *, multi: bool, now: float) -> str:
        parts = [self.state, *((self.account,) if multi else ()), self.label]
        return plain(" · ".join([*parts, age(self.started_ms, now)]))


def candidates(
    kind: str,
    incomplete: str,
    entries: list[Entry],
    *,
    multi: bool,
    now: float,
    account: str = "",
) -> list[Candidate]:
    """The sessions an argument of `kind` can name, as (value, description), in `ccs ls` order.

    The value is the session's name; its id (the pid for an interactive session) is offered too
    when it has no name, when several candidates share the name (which then refuses to resolve),
    or when `incomplete` already starts it.
    """
    mine = [e for e in entries if not account or e.account == account]
    sessions = sorted((e for e in mine if e.completes(kind)), key=Entry.sort_key)
    # A name that is not plain is never offered: the session is offered by its id (and described
    # by its name with the odd characters shown as `?`).
    names: dict[str, int] = {}
    for e in sessions:
        if e.name and is_plain(e.name):
            names[e.name] = names.get(e.name, 0) + 1
    use_id = "use the pid" if kind == ADOPTABLE else "use the id"
    found: dict[str, str] = {}
    for e in sessions:
        detail = e.detail(multi=multi, now=now)
        offered = e.name if is_plain(e.name) else ""
        shared = names.get(offered, 0) > 1
        if offered:
            found.setdefault(offered, f"{names[offered]} sessions, {use_id}" if shared else detail)
        alias = str(e.pid) if kind == ADOPTABLE else e.id
        typed = bool(incomplete) and alias.startswith(incomplete)
        if alias and (not offered or shared or typed):
            found.setdefault(alias, f"{plain(e.name) or '(unnamed)'} · {detail}")
    return safe([(value, help_) for value, help_ in found.items() if value.startswith(incomplete)])


# --- the file -------------------------------------------------------------------------------------


def cache_file(home: Path) -> Path:
    return home / ".cache" / "cc" / "completion.json"


def _records_file(home: Path) -> Path:
    return home / ".local" / "state" / "cc" / "sessions.json"


def _stamp_file(home: Path) -> Path:
    return home / ".cache" / "cc" / "completion.invalidated"


def _invalidated_ns(home: Path) -> int:
    """When ccs last changed something (`invalidate`), in ns; 0 when it never did."""
    try:
        return _stamp_file(home).stat().st_mtime_ns
    except OSError:
        return 0


def save(
    home: Path, entries: list[Entry], *, multi: bool, scope: str, started: float | None = None
) -> None:
    """Keep what a listing showed, for the next Tab. Never raises: a failed save is no save.

    `started` is when that listing began (default: now). A listing that began before the last
    change ccs made may show the world before it, so it is not saved, and the file says when its
    listing began, which `load` compares with the last change as well.
    """
    path = cache_file(home)
    started = time.time() if started is None else started
    if _invalidated_ns(home) >= int(started * 1e9):
        return  # a stop, a new session... finished since this listing began
    body = {
        "v": VERSION,
        "written": time.time(),  # when the file was written: its lifetime counts from here
        "began": started,  # when the listing began: nothing older than a change survives
        "scope": scope,
        "multi": multi,
        "entries": [
            [e.kind, e.live, e.state, e.name, e.id, e.pid, e.account, e.label, e.started_ms, e.ours]
            for e in entries
        ],
    }
    tmp = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".completion-", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(body, handle)
        Path(tmp).chmod(0o600)
        Path(tmp).replace(path)
        if _invalidated_ns(home) >= int(started * 1e9):  # a change landed while it was written
            path.unlink()
    except (OSError, ValueError):
        if tmp:
            with contextlib.suppress(OSError):
                Path(tmp).unlink()


def invalidate(home: Path) -> None:
    """A change ccs made: the next Tab lists again. Never raises.

    No listing that began before this moment is kept either (`save`, `load`).
    """
    with contextlib.suppress(OSError):
        stamp = _stamp_file(home)
        stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp.touch(mode=0o600)
        os.utime(stamp, ns=(time.time_ns(), time.time_ns()))
    with contextlib.suppress(OSError):
        cache_file(home).unlink()


@dataclass(frozen=True)
class Saved:
    entries: list[Entry]
    multi: bool
    scope: str  # "live": only what was running; "all": every record (also stopped ones)
    written: float  # epoch seconds, when the file was written
    began: float  # epoch seconds, when the listing it holds began


def load(home: Path, *, scope: str, now: float | None = None) -> Saved | None:
    """The saved list when it can answer a Tab for `scope`, else None (list as usual)."""
    now = time.time() if now is None else now
    try:
        saved = _read(cache_file(home))
        records = _records_file(home)
        newer = records.exists() and records.stat().st_mtime_ns >= int(saved.began * 1e9)
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, RecursionError):
        return None  # (a damaged file is a file that cannot be used, however it is damaged)
    if _invalidated_ns(home) >= int(saved.began * 1e9):
        return None  # something changed since the listing it holds began
    if newer or not (0 <= now - saved.written <= FRESH):
        return None  # a change ccs made since, or too old (or from the future)
    if saved.scope not in {"all", scope}:
        return None
    return saved


def _read(path: Path) -> Saved:
    """The parsed file, refusing anything but our own private regular file of sane content."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > MAX_BYTES
        ):
            raise ValueError(path)
        data = json.loads(os.read(fd, MAX_BYTES + 1))
    finally:
        os.close(fd)
    if not isinstance(data, dict) or data.get("v") != VERSION:
        raise ValueError(path)
    written, began, rows = data["written"], data["began"], data["entries"]  # (no "began": old)
    scope, multi = data["scope"], data["multi"]
    if (
        isinstance(written, bool)
        or not isinstance(written, int | float)
        or not 0 <= written <= _MAX_EPOCH
        or isinstance(began, bool)
        or not isinstance(began, int | float)
        or not 0 <= began <= _MAX_EPOCH
        or not isinstance(rows, list)
        or scope not in {"live", "all"}
        or not isinstance(multi, bool)
    ):
        raise ValueError(path)
    entries = [_entry(row) for row in rows]  # every row well formed, or none is trusted
    return Saved(entries, multi, scope, float(written), float(began))


_MAX_EPOCH = 1e12  # seconds: far beyond any real clock, far below what a float cannot hold
_MAX_INT = 2**53  # a pid or a millisecond clock never gets near it


def _small_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= _MAX_INT


def _entry(row: object) -> Entry:
    if not isinstance(row, list) or len(row) != _FIELDS:
        raise ValueError(row)
    kind, live, state, name, ident, pid, account, label, started, ours = row
    strings = (kind, state, name, ident, account, label)
    if (
        not all(isinstance(s, str) for s in strings)
        or not isinstance(live, bool)
        or not isinstance(ours, bool)
        or not (pid is None or _small_int(pid))
        or not (started is None or _small_int(started))
    ):
        raise ValueError(row)
    State(state)  # an unknown state is a damaged file
    return Entry(kind, live, state, name, ident, pid, account, label, started, ours)


# --- the Tab that never imports the CLI ----------------------------------------------------------

_VERBS = {  # the first argument of these commands names a session of this kind (tests pin it)
    "attach": LIVE,
    "a": LIVE,
    "stop": LIVE,
    "heal": LIVE,
    "restart": LIVE,
    "peek": LIVE,
    "send": LIVE,
    "rename": LIVE,
    "resume": RESUMABLE,
    "r": RESUMABLE,
    "adopt": ADOPTABLE,
}
_WORDS = 3  # `ccs VERB PREFIX`: anything longer is for the CLI
_PLAIN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-@/ ")


def _zsh(found: list[Candidate]) -> str:
    """Typer's zsh answer for `found` (already `safe`)."""

    def escape(text: str) -> str:
        return (
            text.replace('"', '""')
            .replace("'", "''")
            .replace("$", "\\$")
            .replace("`", "\\`")
            .replace(":", r"\\:")
        )

    if not found:
        return "_files"
    rows: list[str] = []
    for value, help_ in found:
        rows.append(f'"{escape(value)}":"{escape(help_)}"' if help_ else f'"{escape(value)}"')
    return "_arguments '*: :((" + "\n".join(rows) + "))'"


def answer(environ: dict[str, str], home: Path, now: float | None = None) -> str | None:
    """The zsh completion for `ccs VERB PREFIX` from the saved list; None: let the CLI do it."""
    if environ.get("_CCS_COMPLETE") != "complete_zsh":
        return None
    words = environ.get("_TYPER_COMPLETE_ARGS", "").split(" ")
    if len(words) != _WORDS or words[1] not in _VERBS:
        return None
    incomplete = words[2]
    if not set(incomplete) <= _PLAIN or incomplete.startswith("-"):
        return None
    now = time.time() if now is None else now
    kind = _VERBS[words[1]]
    saved = load(home, scope=LIVE if kind != RESUMABLE else "all", now=now)
    if saved is None:
        return None
    found = candidates(kind, incomplete, saved.entries, multi=saved.multi, now=now)
    return _zsh(found)


def entry() -> None:
    """The `ccs` console script: a Tab the saved list answers, else the CLI."""
    try:
        text = answer(dict(os.environ), Path.home())  # ruff: ignore[banned-api] a Tab reads two shell variables, and importing `process` for them costs more than the answer
    except Exception:  # ruff: ignore[blind-except] a Tab never fails here: the CLI answers instead
        text = None
    if text is not None:
        sys.stdout.write(text + "\n")
        return
    from agent_sessions.cli import entry as run  # ruff: ignore[import-outside-top-level] only when the file cannot answer

    run()
