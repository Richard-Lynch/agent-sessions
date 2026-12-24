"""What each Claude account has left (issue #240; the specification is #14 section 8).

Per account, `~/.local/state/cc/usage/<account>.json` (0600, in a 0700 folder) holds two windows
(`five_hour`, `seven_day`: percent used and reset time, from the statusline's `rate_limits`) and the
owner's mark. Nothing else of what arrives is stored, logged or shown. A window is replaced only by
one with a later reset, or the same reset and a higher percent; so samples that arrive late, twice,
in any order or together give one result, and a missing window never clears one. Cooling is worked
out when the file is read, from absolute times, so reading again or restarting never lengthens it.
`status` is the one function that says what an account's evidence means; deciding is the caller's.
"""

import contextlib
import enum
import fcntl
import json
import math
import os
import select
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_sessions.claude import folder as claude_folder
from agent_sessions.claude.process import ambient_env
from agent_sessions.claude.small_json import read_small_json
from agent_sessions.config import Config, Paths, expand, load_config
from agent_sessions.errors import CcError

WINDOWS = {"five_hour": "5-hour", "seven_day": "7-day"}
DEFAULT_ACCOUNT = "default"  # the one account when there is no `[accounts]`
DEFAULT_LIMIT = 100.0  # `limit_percent`: a window at or above this is cooling
DEFAULT_MARK = timedelta(hours=5)
MAX_INPUT = 1 << 20  # a statusline JSON is a few KB
READ_WAIT = 1.0  # ingest gives up on stdin, and on a lock, after this long
LOCK_WAIT = 0.5
MARK_WAIT = 5.0
MAX_PERCENT = 1000.0  # above 100 is clamped (over the limit); beyond this is nonsense
# A window cannot reset further ahead than it is long; the slack is for clocks that disagree.
AHEAD = {"five_hour": timedelta(hours=5), "seven_day": timedelta(days=7)}
CLOCK_SLACK = timedelta(minutes=10)
EXIT_NOT_STORED = 3  # `ingest --exit-status` when nothing was kept
FILE_LIMIT = 16 * 1024
MAX_EPOCH = 253_402_300_799  # the last second datetime can hold (9999-12-31)
VERSION = 1


class UnreadableError(Exception):
    """An evidence file is there but cannot be read (not our JSON, a pipe, too big...)."""


@dataclass(frozen=True)
class Window:
    percent: float  # 0..100
    resets_at: float  # epoch seconds, kept to the millisecond so close resets keep their order


@dataclass(frozen=True)
class Mark:
    marked_at: int
    until: int


@dataclass(frozen=True)
class Evidence:
    windows: dict[str, Window] = field(default_factory=dict)
    mark: Mark | None = None


class Kind(enum.StrEnum):
    AVAILABLE = "available"
    COOLING = "cooling"
    UNKNOWN = "unknown"
    CANNOT_TELL = "cannot tell"


@dataclass(frozen=True)
class Status:
    """`kind` and, for cooling, when it ends and why. Missing data is UNKNOWN, never AVAILABLE."""

    kind: Kind
    until: datetime | None = None
    why: str = ""

    def __str__(self) -> str:
        if self.kind is Kind.COOLING and self.until is not None:
            return f"cooling until {when(self.until)} ({self.why})"
        return f"{self.kind.value} ({self.why})" if self.why else self.kind.value


def _moment(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, UTC)


def when(moment: datetime) -> str:
    local = moment.astimezone()
    today = datetime.now(tz=local.tzinfo).date()
    return f"{local:%H:%M}" if local.date() == today else f"{local:%Y-%m-%d %H:%M}"


# --- reading and writing the file -----------------------------------------------------------------


def evidence_path(state_dir: Path, name: str) -> Path:
    return state_dir / "usage" / f"{name}.json"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _tidy(seconds: float) -> float:
    """Whole seconds as an int, else to the millisecond: the same text for the same moment."""
    return int(seconds) if seconds == int(seconds) else round(seconds, 3)


def _window(raw: object, latest: float) -> Window | None:
    """A valid window out of `raw`; a percent above 100 counts as 100. `None` for anything odd."""
    if not isinstance(raw, dict):
        return None
    percent, reset = _number(raw.get("used_percentage")), _number(raw.get("resets_at"))
    if (
        percent is None
        or reset is None
        or not 0 <= percent <= MAX_PERCENT
        or not 0 < reset <= latest
    ):
        return None
    return Window(min(percent, 100.0), _tidy(reset))


def _mark(raw: object) -> Mark | None:
    if not isinstance(raw, dict) or set(raw) != {"marked_at", "until"}:
        return None
    marked_at, until = _number(raw["marked_at"]), _number(raw["until"])
    if (
        marked_at is None
        or until is None
        or not 0 < marked_at <= MAX_EPOCH
        or not 0 < until <= MAX_EPOCH
    ):
        return None
    return Mark(int(marked_at), int(until))


def _decode(data: object) -> Evidence | None:
    if not isinstance(data, dict) or data.get("v") != VERSION:
        return None
    if set(data) - {"v", "mark", *WINDOWS}:
        return None
    windows: dict[str, Window] = {}
    for key in WINDOWS:
        if key in data:
            found = _window(data[key], MAX_EPOCH)
            if found is None:
                return None
            windows[key] = found
    mark = None
    if "mark" in data:
        mark = _mark(data["mark"])
        if mark is None:
            return None
    return Evidence(windows, mark)


def _encode(evidence: Evidence) -> str:
    body: dict[str, object] = {"v": VERSION}
    for key, found in evidence.windows.items():
        body[key] = {"used_percentage": found.percent, "resets_at": found.resets_at}
    if evidence.mark is not None:
        body["mark"] = {"marked_at": evidence.mark.marked_at, "until": evidence.mark.until}
    return json.dumps(body, sort_keys=True) + "\n"


def _link_problem(path: Path) -> str | None:
    """Why `path`'s folder cannot be used, when it is a link (never followed, never removed)."""
    if path.parent.is_symlink():
        return f"{path.parent} is a link, which ccs does not follow; remove the link"
    return None


def read(path: Path) -> Evidence | None:
    """The stored evidence; `None` when there is none.

    Raises:
        UnreadableError: the file exists and cannot be read.
    """
    try:
        if path.parent.is_symlink() or stat.S_ISLNK(path.lstat().st_mode):
            raise UnreadableError  # never read through a link: it could be another account's file
    except FileNotFoundError:
        return None
    except OSError as error:
        raise UnreadableError from error
    data = read_small_json(path, FILE_LIMIT)
    found = None if data is None else _decode(data)
    if found is None:
        raise UnreadableError
    return found


@contextlib.contextmanager
def _locked(path: Path, wait: float) -> Generator[bool]:
    """Yields whether the account's lock was had within `wait` seconds (and holds it if so)."""
    if path.parent.is_symlink():
        raise UnreadableError  # never write through a linked folder
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd = os.open(
        path.parent / f".{path.stem}.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.005)
        yield True
    finally:
        os.close(fd)


def update(path: Path, change: Callable[[Evidence], Evidence], wait: float) -> bool:
    """Store `change(stored)` under the lock, writing only when it differs.

    Returns False when the lock was not had in `wait` seconds (nothing changed).

    Raises:
        UnreadableError: the stored file is unreadable; it is left as it is.
    """
    with _locked(path, wait) as held:
        if not held:
            return False
        before = read(path) or Evidence()
        after = change(before)
        if after == before:
            return True
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.")  # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(_encode(after))
                out.flush()
                os.fsync(out.fileno())
            Path(tmp).replace(path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return True


def evidence_of(state_dir: Path, name: str) -> Evidence | None:
    """The stored windows of account `name`; None when there are none or they cannot be read."""
    if _link_problem(evidence_path(state_dir, name)):
        return None
    try:
        return read(evidence_path(state_dir, name))
    except UnreadableError:
        return None


# --- what the evidence says -----------------------------------------------------------------------


def status(
    state_dir: Path, name: str, *, limit: float = DEFAULT_LIMIT, now: datetime | None = None
) -> Status:
    """Is account `name` available, cooling until when, unknown, or can it not be told?

    Cooling ends at the latest of: the reset of each window at or above `limit` that has not reset,
    and the owner's mark if it has not ended. No evidence, or none still in force, is unknown.
    """
    moment = (now or datetime.now(UTC)).timestamp()
    linked = _link_problem(evidence_path(state_dir, name))
    if linked:
        return Status(Kind.CANNOT_TELL, why=linked)
    try:
        found = read(evidence_path(state_dir, name))
    except UnreadableError:
        return Status(Kind.CANNOT_TELL, why=f"unreadable; `ccs usage clear {name}` removes it")
    if found is None:
        return Status(Kind.UNKNOWN)
    live: list[str] = []
    ends: list[tuple[float, str]] = []
    for key, label in WINDOWS.items():
        window = found.windows.get(key)
        if window is not None and window.resets_at > moment:
            live.append(f"{label} {round(window.percent, 1):g}%")
            if window.percent >= limit:
                ends.append((window.resets_at, live[-1]))
    if found.mark is not None and found.mark.until > moment:
        ends.append((found.mark.until, "marked"))
    if ends:
        end = max(at for at, _ in ends)
        why = ", ".join(text for at, text in ends if at == end)
        return Status(Kind.COOLING, datetime.fromtimestamp(end, UTC), why)
    return Status(Kind.AVAILABLE, why=", ".join(live)) if live else Status(Kind.UNKNOWN)


# --- ingest: the statusline's JSON on stdin -------------------------------------------------------


def sample(data: object, now: float) -> dict[str, Window]:
    """The valid windows of one statusline JSON; everything else in it is dropped unread."""
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(limits, dict):
        return {}
    found = {
        key: _window(limits.get(key), now + (AHEAD[key] + CLOCK_SLACK).total_seconds())
        for key in WINDOWS
    }
    return {key: window for key, window in found.items() if window is not None}


def merged(stored: Evidence, new: dict[str, Window]) -> Evidence:
    """`stored` with each new window kept if it ends later (or ties and is higher)."""
    windows = dict(stored.windows)
    for key, window in new.items():
        old = windows.get(key)
        windows[key] = (
            window if old is None else max(old, window, key=lambda w: (w.resets_at, w.percent))
        )
    return Evidence(windows, stored.mark)


def _same_folder(home: Path, caller: str | None) -> bool:
    """With no `[accounts]`: does a process with `CLAUDE_CONFIG_DIR=caller` use the folder ccs does?

    ccs's own folder is `claude.folder.resolve` of its environment (issue #242); a statusline
    under another folder is another login, so it is not credited to the one account.
    """
    mine = claude_folder.resolve(home, ambient_env()).path
    theirs = claude_folder.resolve(home, {} if caller is None else {claude_folder.ENV: caller})
    return theirs.path == mine


def account_here(config: Config, home: Path, folder: str | None) -> str | None:
    """The account a process with `CLAUDE_CONFIG_DIR=folder` (None: unset) runs under, or None.

    The folder must be an account's string exactly (Claude keys the login on it); unset is the
    home account. Anything else is never credited to an account.
    """
    if config.accounts is None:
        return DEFAULT_ACCOUNT if _same_folder(home, folder) else None
    for account in config.accounts.accounts:
        if account.home and folder is None:
            return account.name
        if not account.home and folder == str(
            expand(account.config_dir, home)
        ):  # as accounts.config_dir
            return account.name
    return None


def read_input(fd: int, wait: float = READ_WAIT) -> bytes | None:
    """All of `fd` up to its end; `None` when it is over `MAX_INPUT` or takes longer than `wait`."""
    deadline = time.monotonic() + wait
    chunks: list[bytes] = []
    size = 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return None
        chunk = os.read(fd, 65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > MAX_INPUT:
            return None
        chunks.append(chunk)


def ingest(fd: int, home: Path, folder: str | None, now: float | None = None) -> bool:
    """Store the windows in the JSON on `fd` for the account `folder` names. Prints nothing.

    True when the evidence now holds them (stored, or already there); False when nothing was
    stored: no valid window, no account, a busy lock.
    """
    raw = read_input(fd)
    if raw is None:
        return False
    moment = time.time() if now is None else now
    found = sample(json.loads(raw), moment)
    config = load_config(home) if found else None
    name = account_here(config, home, folder) if config else None
    if config is None or name is None:
        return False
    path = evidence_path(Paths.build(home, config).state_dir, name)
    return update(path, lambda stored: merged(stored, found), LOCK_WAIT)


def ingest_quietly(fd: int, home: Path, folder: str | None, now: float | None = None) -> bool:
    """`ingest`, never raising: a malformed input, lock or file changes nothing (False)."""
    try:
        return ingest(fd, home, folder, now)
    except Exception:  # ruff: ignore[blind-except] whatever is wrong, the statusline carries on
        return False


def ingest_main(*, exit_status: bool = False) -> None:
    """`ccs usage ingest`: prints nothing, never fails, waits little; whatever comes in, exit 0.

    With `exit_status` (a statusline that must know whether its sample was kept) the exit is 3
    when nothing was stored, still silent; without it, always 0.
    """
    try:
        stored = ingest_quietly(
            sys.stdin.fileno(), Path.home(), ambient_env().get("CLAUDE_CONFIG_DIR")
        )
    except Exception:  # ruff: ignore[blind-except] no stdin at all is still not a failure
        stored = False
    if exit_status and not stored:
        sys.exit(EXIT_NOT_STORED)


# --- the owner's commands -------------------------------------------------------------------------


def load(home: Path) -> tuple[Config, Path]:
    """The config and the state folder, for the commands (no `claude` needed)."""
    config = load_config(home)
    return config, Paths.build(home, config).state_dir


def names(config: Config) -> tuple[str, ...]:
    """The accounts there are: `[accounts]`' in order, else just the default one."""
    if config.accounts is None:
        return (DEFAULT_ACCOUNT,)
    return tuple(a.name for a in config.accounts.accounts)


def _known(config: Config, name: str) -> str:
    if name not in names(config):
        msg = f"{name!r} is not an account (accounts: {', '.join(names(config))})"
        raise CcError(msg)
    return name


def mark(
    config: Config, state_dir: Path, name: str, until: datetime, now: datetime | None = None
) -> Mark:
    """Record that `name` is cooling until `until` (replacing an earlier mark; windows kept)."""
    path = evidence_path(state_dir, _known(config, name))
    if linked := _link_problem(path):
        raise CcError(linked)
    moment = now or datetime.now(UTC)
    if until <= moment:
        msg = "the mark's end is not in the future"
        raise CcError(msg)
    made = Mark(int(moment.timestamp()), int(until.timestamp()))
    try:
        held = update(path, lambda stored: Evidence(stored.windows, made), MARK_WAIT)
    except UnreadableError as error:
        msg = f"cannot read {path}; `ccs usage clear {name}` removes it"
        raise CcError(msg) from error
    if not held:
        msg = f"{path} is busy; try again"
        raise CcError(msg)
    return made


def clear(config: Config, state_dir: Path, name: str) -> bool:
    """Remove all of `name`'s evidence, windows and mark; False when there was none."""
    path = evidence_path(state_dir, _known(config, name))
    if linked := _link_problem(path):
        raise CcError(linked)
    if not path.parent.is_dir():
        return False
    with _locked(path, MARK_WAIT) as held:
        if not held:
            msg = f"{path} is busy; try again"
            raise CcError(msg)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    return True


@dataclass(frozen=True)
class Row:
    account: str
    status: Status
    evidence: Evidence | None
    updated: datetime | None  # when the file last changed

    def as_dict(self) -> dict[str, object]:
        def iso(epoch: float) -> str:
            return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        found = self.evidence or Evidence()
        return {
            "account": self.account,
            "state": self.status.kind.name.lower(),
            "until": self.status.until and iso(self.status.until.timestamp()),
            "why": self.status.why,
            "windows": {
                key: {"used_percentage": w.percent, "resets_at": iso(w.resets_at)}
                for key, w in found.windows.items()
            },
            "mark": found.mark
            and {"marked_at": iso(found.mark.marked_at), "until": iso(found.mark.until)},
            "updated": self.updated and iso(self.updated.timestamp()),
        }


def report(config: Config, state_dir: Path, now: datetime | None = None) -> list[Row]:
    """Every account's evidence and what it means now."""
    limit = config.accounts.limit_percent if config.accounts else DEFAULT_LIMIT
    rows: list[Row] = []
    for name in names(config):
        path = evidence_path(state_dir, name)
        found = None
        with contextlib.suppress(UnreadableError):
            found = read(path)
        updated = None
        with contextlib.suppress(OSError):
            updated = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        rows.append(Row(name, status(state_dir, name, limit=limit, now=now), found, updated))
    return rows


def format_rows(rows: list[Row]) -> str:
    """The table `ccs usage` prints."""
    head = ("ACCOUNT", "STATUS", "5-HOUR", "7-DAY", "UPDATED")
    body: list[tuple[str, ...]] = [head]
    for row in rows:
        cells = [row.account, str(row.status)]
        for key in WINDOWS:
            window = (row.evidence or Evidence()).windows.get(key)
            cells.append(
                f"{round(window.percent, 1):g}% to {when(_moment(window.resets_at))}"
                if window
                else "-"
            )
        cells.append(when(row.updated) if row.updated else "-")
        body.append(tuple(cells))
    widths = [max(len(line[i]) for line in body) for i in range(len(head))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip() for line in body
    )
