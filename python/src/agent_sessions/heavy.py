"""`ccs heavy -- COMMAND`: run COMMAND once one of the machine's heavy-job slots is free.

How it works, in one paragraph. A slot is a file under `~/.local/state/cc/heavy/` with an
exclusive `flock` on it. `ccs heavy` takes a free slot and then *becomes* COMMAND (`exec`), handing
the open lock file down: the process that loads the machine is the process that holds the slot, so
the same pid, exit status, signals, terminal, input, output and working directory, and nothing of
ccs left running. The operating system drops a lock when the last process holding the file open
ends, so a holder that dies any way at all (`kill -9` included) frees its slot with no daemon, no
timeout and no clean-up run.

What `flock` alone gets wrong, and what is done about it:

* A process COMMAND left behind (a daemon, `make`'s orphaned children) inherited the open file and
  would keep the slot for good. The slot file records the holder's pid and the time it took the
  slot; a waiter that finds the lock held while that process is gone (or its pid now belongs to a
  newer process) replaces the slot file with a new one. The leftover keeps a lock on a file nobody
  looks at any more. So the slot follows the command ccs ran, not what it left behind.
* Order. A waiter registers a ticket file it holds a lock on (a dead waiter's file is simply
  ignored) and may take a slot only when fewer waiters are ahead of it than there are free slots,
  so tickets are served in order and nobody is passed. A waiter that stops answering for
  `WAITER_STALE` seconds (Ctrl+Z, a closed laptop) is skipped until it wakes, then keeps its place.
* Every decision (register, count, take, replace) runs under one short `queue.lock`, so two
  processes never decide at once.

Nothing here needs the network or a running ccs service. If the queue breaks in any way, it warns
once and runs the command: the queue never blocks a command because of its own fault.

The state never holds the command line (arguments can hold secrets): only the program's name and,
for `make`, its target names.
"""

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from agent_sessions.claude.process import ambient_env
from agent_sessions.claude.terminal_text import printable
from agent_sessions.config import config_path, load_config

EXIT_TIMEOUT = 75  # `--max-wait` ran out; the command did not start (sysexits EX_TEMPFAIL)
EXIT_USAGE = 2
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127

MARKER = "CCS_HEAVY_SLOT"  # `fd:device:inode:file` of the slot the process holds, for nesting
POLL = 0.25  # seconds between looks at the queue while waiting
HEARTBEAT = 1.0  # how often a waiter shows it is alive
WAITER_STALE = 10.0  # a waiter silent this long is skipped until it answers again
QUEUE_LOCK_WAIT = 5.0  # longer than this the queue is broken: warn and run the command
REPEAT_NOTICE = 120.0  # seconds between the repeats of the "waiting" line
REUSE_CHECK = 15.0  # how often a waiter checks that a holder's pid is still that holder
HIGH_FD = 100  # the slot's descriptor is moved up, out of the way of a script's `exec 3>file`
START_SLACK = 2.0  # seconds a process may seem to have started after the slot was taken (ps rounds)
INHERITED = True  # the slot's descriptor is passed on to the command
MAX_TARGETS = 3
MAX_SHOWN = 60  # characters of a name shown to other people's terminals
UNNAMED = "command"  # shown for a program name that is not a plain word
MARKER_PARTS = 4
SECONDS_A_MINUTE = 60
MINUTES_AN_HOUR = 60
MARKER_PARTS = 4
SECONDS_A_MINUTE = 60
MINUTES_AN_HOUR = 60
SAFE_WORD = re.compile(r"\A[A-Za-z0-9_./:+@%-]{1,100}\Z")
SAFE_TARGET = re.compile(r"\A[A-Za-z0-9_.:+@%-]{1,40}\Z")  # no "/": a path is shown as nothing
_OPTIONS_WITH_VALUE = frozenset({"-C", "-f", "-I", "-o", "-W", "-E"})
_OPTIONS_WITH_NUMBER = frozenset({"-j", "-l"})
_LONG_OPTIONS_WITH_VALUE = frozenset(
    {"--directory", "--file", "--makefile", "--include-dir", "--old-file", "--what-if", "--eval"}
)
_SLOT_NAME = re.compile(r"\Aslot-(\d+)\.lock\Z")
_WAIT_NAME = re.compile(r"\Await-(\d{20})\.json\Z")

USAGE = """\
usage: ccs heavy [--max-wait SECONDS] [--] COMMAND [ARG...]
       ccs heavy [--json]

Run COMMAND (a program and its arguments, not a shell line) once one of the machine's heavy-job
slots is free, and as if ccs were not there: the same exit status, signals, terminal and working
directory. With no COMMAND, list who holds the slots and who waits.

  --max-wait SECONDS  give up after waiting this long: exit 75, the command not started
                      (0: do not wait at all)
  --json              the listing as JSON

The number of slots is `[heavy] slots` in ~/.config/cc/config.toml (default 1).
"""


class QueueFaultError(Exception):
    """The queue itself is broken (not the command): warn once and run the command."""


class GaveUpError(Exception):
    """`--max-wait` ran out."""


# --- what is shown about a job --------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    """Who is behind a slot or a place in the line. Never the command line, only its name."""

    pid: int
    session: str
    repo: str
    worktree: str
    program: str
    targets: tuple[str, ...]
    since: float

    @property
    def command(self) -> str:
        return " ".join([self.program, *self.targets])

    def as_json(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "session": self.session,
            "repo": self.repo,
            "worktree": self.worktree,
            "program": self.program,
            "targets": list(self.targets),
            "command": self.command,
            "since": self.since,
        }

    def where(self) -> str:
        who = f'session "{self.session}"' if self.session else "no session"
        place = f"{self.repo} ({self.worktree})" if self.worktree else self.repo
        return f"{who} in {place}" if place else who


def tidy(text: str) -> str:
    """`text` safe to print on someone else's terminal.

    No control characters, no line breaks, one space between words, at most `MAX_SHOWN` long.
    Applied when a record is read, so an old or altered one is covered too.
    """
    return " ".join(printable(text).split())[:MAX_SHOWN]


def _str(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    return tidy(value) if isinstance(value, str) else ""


def _program_name(word: str) -> str:
    """The program's file name if the whole word `word`, as given, is plain; else `UNNAMED`.

    The raw word is judged before anything is cut from it: `TOKEN=abc/hunter2` must not become
    `hunter2`. Any `=`, space, control character or odd symbol anywhere in it means `UNNAMED`.
    """
    plain = SAFE_WORD.match(word) is not None and "=" not in word
    name = word.rsplit("/", 1)[-1]
    return name if plain and name else UNNAMED


def _job_from(raw: object) -> Job | None:
    if not isinstance(raw, dict):
        return None
    pid, since, targets = raw.get("pid"), raw.get("since"), raw.get("targets")
    if not isinstance(pid, int) or not isinstance(since, int | float):
        return None
    words = (
        tuple(t for t in targets if isinstance(t, str) and SAFE_TARGET.match(t))
        if isinstance(targets, list)
        else ()
    )
    return Job(
        pid=pid,
        session=_str(raw, "session"),
        repo=_str(raw, "repo"),
        worktree=_str(raw, "worktree"),
        program=_program_name(raw["program"] if isinstance(raw.get("program"), str) else ""),
        targets=words,
        since=float(since),
    )


def _read_job(path: Path) -> Job | None:
    try:
        return _job_from(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def command_label(argv: list[str]) -> tuple[str, tuple[str, ...]]:
    """The program's name and, for make, its targets: all that is ever shown or stored.

    Arguments can hold secrets (`make deploy TOKEN=…`), so a variable assignment, an option and
    anything that is not a plain word is dropped, and so is the program's directory.
    """
    program = _program_name(argv[0]) if argv else UNNAMED
    if program not in {"make", "gmake"}:
        return program, ()
    targets: list[str] = []
    skip = False
    for word in argv[1:]:
        if skip:
            skip = False
            continue
        if word == "--":
            continue
        if word in _OPTIONS_WITH_VALUE or word in _LONG_OPTIONS_WITH_VALUE:
            skip = True
        elif word in _OPTIONS_WITH_NUMBER:
            skip = False  # `-j 4` and `-j` are both fine: a bare number is dropped below
        elif word.startswith("-") or "=" in word or not SAFE_TARGET.match(word) or word.isdigit():
            continue
        else:
            targets.append(word)
    return program, tuple(targets[:MAX_TARGETS])


def repo_of(folder: Path) -> tuple[str, str]:
    """`(repo, worktree)` of the git checkout `folder` is in.

    The repo is the main repository's folder name, and the worktree the folder's own name when it
    is a linked worktree. Outside git the repo is the folder's own name.
    """
    for here in (folder, *folder.parents)[:40]:
        git = here / ".git"
        try:
            if git.is_dir():
                return here.name, ""
            if git.is_file():
                first = git.read_text(encoding="utf-8").split("\n", 1)[0]
                gitdir = Path(first.removeprefix("gitdir:").strip())
                if "worktrees" in gitdir.parts:
                    return gitdir.parent.parent.parent.name, here.name
                return here.name, ""
        except OSError:
            continue
    return folder.name, ""


def _session_name(home: Path, env: dict[str, str]) -> str:
    """The name of the Claude session this runs in: ccs's record of it, else its short id."""
    uuid = env.get("CLAUDE_CODE_SESSION_ID", "")
    if not uuid:
        return ""
    try:
        records: object = json.loads(
            (home / ".local" / "state" / "cc" / "sessions.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return uuid[:8]
    record = records.get(uuid) if isinstance(records, dict) else None
    name = record.get("name") if isinstance(record, dict) else None
    return name if isinstance(name, str) and name else uuid[:8]


def this_job(argv: list[str], home: Path, env: dict[str, str]) -> Job:
    program, targets = command_label(argv)
    try:
        repo, worktree = repo_of(Path.cwd())
    except OSError:
        repo, worktree = "", ""
    return Job(
        pid=os.getpid(),
        session=_session_name(home, env),
        repo=repo,
        worktree=worktree,
        program=program,
        targets=targets,
        since=time.time(),
    )


# --- the state folder -----------------------------------------------------------------------------


def state_dir(home: Path) -> Path:
    return home / ".local" / "state" / "cc" / "heavy"


def _write_json(path: Path, data: dict[str, object]) -> None:
    """Replace `path` with `data` in one step, so a reader never sees half of it."""
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(data))
    temp.replace(path)


@contextmanager
def _queue_lock(directory: Path, wait: float) -> Generator[None]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    fd = os.open(directory / "queue.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    msg = "another ccs heavy holds the queue lock for too long"
                    raise QueueFaultError(msg) from error
                time.sleep(0.005)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _is_locked(path: Path) -> bool | None:
    """Whether another open file holds the lock on `path`; `None` when there is no such file."""
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _lock_now(fd: int) -> bool:
    """Lock `fd`, trying a few times: a `ccs ls` probing the same file holds it for a moment."""
    for _ in range(5):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            time.sleep(0.002)
        else:
            return True
    return False


def _process_started(pid: int) -> float | None:
    """When `pid` started (epoch seconds), or `None` when this system cannot say."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        boot = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
            if line.startswith("btime ")
        )
        return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    ps = shutil.which("ps")
    if ps is None:
        return None
    try:
        done = subprocess.run(
            [ps, "-o", "lstart=", "-p", str(pid)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            env={"LC_ALL": "C", "LANG": "C"},
        )
        return time.mktime(time.strptime(done.stdout.strip(), "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass
class _Reuse:
    """Remembers when a holder's pid was last checked against its start time (a process spawn).

    Without `exact` only whether the pid exists is checked: for a listing that must stay cheap.
    """

    exact: bool = True
    checked: dict[tuple[int, float], tuple[float, bool]] = field(default_factory=dict)

    def holder_alive(self, job: Job, *, now: float) -> bool:
        """Whether the process that took the slot is still there (not a newer one with its pid)."""
        if not _pid_exists(job.pid):
            return False
        if not self.exact:
            return True
        key = (job.pid, job.since)
        last = self.checked.get(key)
        if last is not None and now - last[0] < REUSE_CHECK:
            return last[1]
        started = _process_started(job.pid)
        alive = started is None or started <= job.since + START_SLACK
        self.checked[key] = (now, alive)
        return alive


# --- slots and the line ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotState:
    index: int
    state: str  # "free", "busy" (a live holder) or "leftover" (locked, but its holder is gone)
    job: Job | None


@dataclass(frozen=True)
class Place:
    ticket: int
    job: Job
    stalled: bool


@dataclass(frozen=True)
class Slot:
    """A slot this process holds: the open, inheritable lock file."""

    index: int
    fd: int
    device: int
    inode: int

    @property
    def marker(self) -> str:
        return f"{self.fd}:{self.device}:{self.inode}:slot-{self.index}.lock"


def _slot_indices(directory: Path, count: int) -> list[int]:
    found = {int(m.group(1)) for name in _names(directory) if (m := _SLOT_NAME.match(name))}
    return sorted(found | set(range(count)))


def _names(directory: Path) -> list[str]:
    try:
        return [entry.name for entry in directory.iterdir()]
    except FileNotFoundError:
        return []


def slot_states(directory: Path, count: int, reuse: _Reuse, now: float) -> list[SlotState]:
    states: list[SlotState] = []
    for index in _slot_indices(directory, count):
        held = _is_locked(directory / f"slot-{index}.lock")
        if not held:
            states.append(SlotState(index, "free", None))
            continue
        job = _read_job(directory / f"slot-{index}.json")
        if job is not None and not reuse.holder_alive(job, now=now):
            states.append(SlotState(index, "leftover", job))
        else:
            states.append(SlotState(index, "busy", job))
    return states


def line_up(directory: Path, *, mine: int | None, prune: bool, now: float) -> list[Place]:
    """The live waiters, oldest ticket first. With `prune`, a dead waiter's file is removed."""
    places: list[Place] = []
    for name in sorted(_names(directory)):
        found = _WAIT_NAME.match(name)
        if found is None:
            continue
        ticket, path = int(found.group(1)), directory / name
        job = _read_job(path)
        if ticket == mine:
            if job is not None:
                places.append(Place(ticket, job, stalled=False))
            continue
        held = _is_locked(path)
        if held is None:
            continue
        if not held:
            if prune:
                path.unlink(missing_ok=True)
            continue
        try:
            silent = now - path.stat().st_mtime
        except OSError:
            continue
        if job is not None:
            places.append(Place(ticket, job, stalled=silent > WAITER_STALE))
    return places


@dataclass
class _Waiter:
    ticket: int
    fd: int
    path: Path
    heartbeat: float = 0.0

    def beat(self, now: float) -> None:
        if now - self.heartbeat >= HEARTBEAT:
            self.heartbeat = now
            os.utime(self.fd, None)

    def present(self) -> bool:
        """Whether the ticket file is still where it was (someone may have cleared the folder)."""
        try:
            return self.path.stat().st_ino == os.fstat(self.fd).st_ino
        except OSError:
            return False

    def leave(self) -> None:
        self.path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            os.close(self.fd)


def _register(directory: Path, job: Job) -> _Waiter:
    """Take a ticket: a file named by a number above every other, locked until this ends."""
    highest = max(
        (int(m.group(1)) for name in _names(directory) if (m := _WAIT_NAME.match(name))), default=0
    )
    ticket = max(time.time_ns(), highest + 1)
    path = directory / f"wait-{ticket:020d}.json"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        locked = _lock_now(fd)
        if locked:
            os.write(fd, json.dumps(job.as_json()).encode())
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    if not locked:
        os.close(fd)
        path.unlink(missing_ok=True)
        msg = "cannot lock a new ticket"
        raise QueueFaultError(msg)
    return _Waiter(ticket, fd, path, time.monotonic())


def _claim(directory: Path, state: SlotState, job: Job) -> Slot | None:
    """Lock slot `state.index` for this process and write who holds it; `None` if it is not free."""
    path = directory / f"slot-{state.index}.lock"
    if state.state == "leftover":
        path.unlink(missing_ok=True)  # the leftover keeps a lock on a file nobody looks at now
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not _lock_now(fd):
            os.close(fd)
            return None
        held, here = os.fstat(fd), path.stat()
        if (held.st_dev, held.st_ino) != (here.st_dev, here.st_ino):
            os.close(fd)
            return None
        _write_json(directory / f"slot-{state.index}.json", job.as_json())
    except OSError:
        os.close(fd)
        raise
    try:
        high = fcntl.fcntl(fd, fcntl.F_DUPFD, HIGH_FD)
    except OSError:
        high = fd
    else:
        os.close(fd)
    os.set_inheritable(high, INHERITED)
    return Slot(state.index, high, held.st_dev, held.st_ino)


@dataclass
class _Config:
    """`[heavy] slots`, re-read when the file changes, so a change applies to a running queue."""

    home: Path
    slots: int
    stamp: int = -1

    @classmethod
    def load(cls, home: Path) -> "_Config":
        loaded = cls(home, load_config(home).heavy.slots)
        loaded.stamp = loaded._stamp()
        return loaded

    def _stamp(self) -> int:
        try:
            return config_path(self.home).stat().st_mtime_ns
        except OSError:
            return 0

    def refresh(self) -> None:
        stamp = self._stamp()
        if stamp != self.stamp:
            self.stamp = stamp
            with contextlib.suppress(Exception):  # a bad edit keeps the last good number
                self.slots = load_config(self.home).heavy.slots


@dataclass
class Waiting:
    """What a waiter saw on its last look: who holds the slots and how many wait before it."""

    holders: list[Job]
    busy: int
    slots: int
    ahead: int


def _try_take(
    directory: Path, config: _Config, waiter: _Waiter | None, job: Job, reuse: _Reuse
) -> tuple[_Waiter | None, Slot | Waiting]:
    """One look at the queue, under the queue lock: take a slot if this job's turn has come."""
    now = time.time()
    with _queue_lock(directory, QUEUE_LOCK_WAIT):
        config.refresh()
        if waiter is None or not waiter.present():
            if waiter is not None:
                waiter.leave()
            waiter = _register(directory, job)
        waiter.beat(time.monotonic())
        states = slot_states(directory, config.slots, reuse, now)
        for state in states:  # free slots above the configured number are tidied away
            if state.state == "free" and state.index >= config.slots:
                (directory / f"slot-{state.index}.lock").unlink(missing_ok=True)
                (directory / f"slot-{state.index}.json").unlink(missing_ok=True)
        busy = [s for s in states if s.state == "busy"]
        line = line_up(directory, mine=waiter.ticket, prune=True, now=now)
        ahead = sum(1 for p in line if p.ticket < waiter.ticket and not p.stalled)
        free = [s for s in states if s.state != "busy" and s.index < config.slots]
        if ahead < config.slots - len(busy) and free:
            slot = _claim(directory, free[0], job)
            if slot is not None:
                waiter.leave()
                return None, slot
        holders = [s.job for s in busy if s.job is not None]
        return waiter, Waiting(holders, len(busy), config.slots, ahead)


# --- nesting --------------------------------------------------------------------------------------


def inherited_slot(env: dict[str, str], directory: Path) -> bool:
    """Whether this process holds a slot already, handed down by the `ccs heavy` above it.

    The marker names a descriptor, the file's device and inode and its name. It counts only if
    that descriptor is open on that very file and the name still points at it: a marker that
    outlived its slot (the file was replaced, the descriptor was closed or is another file now) is
    refused, so a session started from inside a heavy job queues like any other.
    """
    parts = env.get(MARKER, "").split(":", 3)
    if len(parts) != MARKER_PARTS or not all(p.isdigit() for p in parts[:3]):
        return False
    fd, device, inode, name = int(parts[0]), int(parts[1]), int(parts[2]), parts[3]
    if _SLOT_NAME.match(name) is None:
        return False
    try:
        held, named = os.fstat(fd), (directory / name).stat()
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (device, inode) == (named.st_dev, named.st_ino)


# --- showing -----


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < SECONDS_A_MINUTE:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    if minutes < MINUTES_AN_HOUR:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _since(since: float, now: float) -> str:
    return f"since {time.strftime('%H:%M', time.localtime(since))} ({_ago(now - since)} ago)"


@dataclass(frozen=True)
class Snapshot:
    slots: int
    holders: tuple[tuple[int, Job | None, str], ...]  # (slot, who, "busy" | "leftover")
    waiters: tuple[Place, ...]

    @property
    def active(self) -> bool:
        return any(state == "busy" for _, _, state in self.holders) or bool(self.waiters)

    def as_json(self) -> dict[str, object]:
        return {
            "slots": self.slots,
            "holders": [
                {"slot": index, "state": state, **(job.as_json() if job else {})}
                for index, job, state in self.holders
            ],
            "waiters": [
                {"position": n, "stalled": place.stalled, **place.job.as_json()}
                for n, place in enumerate(self.waiters, 1)
            ],
        }


def snapshot(home: Path, *, slots: int = 0, exact: bool = True) -> Snapshot | None:
    """Who holds the slots and who waits, read without touching anything; `None` if never used."""
    directory = state_dir(home)
    names = _names(directory)
    if not names:
        return None
    now = time.time()
    states = slot_states(directory, 0, _Reuse(exact=exact), now)
    holders = tuple((s.index, s.job, s.state) for s in states if s.state != "free")
    waiters = tuple(line_up(directory, mine=None, prune=False, now=now))
    return Snapshot(slots, holders, waiters)


def dashboard_line(home: Path) -> str:
    """The one line `ccs list` shows when something holds a slot or waits; "" otherwise."""
    try:
        seen = snapshot(home, exact=False)
    except OSError:
        return ""
    if seen is None or not seen.active:
        return ""
    running = [job for _, job, state in seen.holders if state == "busy"]
    names = ", ".join(job.command for job in running if job is not None)
    waiting = f", {len(seen.waiters)} waiting" if seen.waiters else ""
    return (
        f"heavy jobs: {len(running)} running{f' ({names})' if names else ''}{waiting} (ccs heavy)"
    )


def render(seen: Snapshot, now: float) -> str:
    busy = [(i, job) for i, job, state in seen.holders if state == "busy"]
    lines = [f"slots: {len(busy)} of {seen.slots} in use"]
    if not busy and not seen.waiters:
        lines.append("nothing is running or waiting")
    for index, job in busy:
        if job is None:
            lines.append(f"  running  slot {index}  a job that left no record of itself")
        else:
            who = f"{job.where()}: {job.command}, {_since(job.since, now)}, pid {job.pid}"
            lines.append(f"  running  slot {index}  {who}")
    for index, job, state in seen.holders:
        if state == "leftover" and job is not None:
            lines.append(
                f"  ended    slot {index}  {job.command} (pid {job.pid}) has ended; a process"
                " it left behind still has the lock, and the slot is free to the next job"
            )
    for position, place in enumerate(seen.waiters, 1):
        stalled = "  (not answering)" if place.stalled else ""
        lines.append(
            f"  waiting  #{position}  {place.job.where()}: {place.job.command}, "
            f"queued {_ago(now - place.job.since)} ago{stalled}"
        )
    return "\n".join(lines)


def _waiting_line(seen: Waiting, now: float, *, waited: float, first: bool) -> str:
    if seen.holders:
        held = "; ".join(
            f"{job.where()}: {job.command}, {_since(job.since, now)}" for job in seen.holders
        )
        by = f"held by {held}"
    else:
        by = "held by another job (no details recorded)"
    head = "waiting for a free slot" if first else f"still waiting ({_ago(waited)})"
    ahead = f", {seen.ahead} ahead of you" if seen.ahead else ""
    return f"ccs heavy: {head} ({seen.busy} of {seen.slots} in use{ahead}); {by}."


def _say(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


# --- running -----


def acquire(
    argv: list[str], max_wait: float | None, home: Path, env: dict[str, str]
) -> Slot | None:
    """A slot for `argv`, waiting for one; `None` when it already runs inside a held slot.

    Raises:
        GaveUpError: `max_wait` seconds passed without a slot.
        QueueFaultError: the queue cannot be used.
    """
    directory = state_dir(home)
    if inherited_slot(env, directory):
        return None
    try:
        config = _Config.load(home)
    except Exception as error:
        msg = f"cannot read the config ({error})"
        raise QueueFaultError(msg) from error
    job, reuse = this_job(argv, home, env), _Reuse()
    started = time.monotonic()
    deadline = None if max_wait is None else started + max_wait
    waiter: _Waiter | None = None
    last_said = -REPEAT_NOTICE
    said = False
    try:
        while True:
            try:
                waiter, found = _try_take(directory, config, waiter, job, reuse)
            except OSError as error:
                msg = f"cannot use {directory}: {error.strerror or error}"
                raise QueueFaultError(msg) from error
            if isinstance(found, Slot):
                if said:
                    _say(
                        f"ccs heavy: a slot is free after {_ago(time.monotonic() - started)};"
                        f" starting {job.command}."
                    )
                return found
            now, waited = time.monotonic(), time.monotonic() - started
            if deadline is not None and now >= deadline:
                note = _waiting_line(found, time.time(), waited=waited, first=True)
                msg = (
                    f"{note.removeprefix('ccs heavy: ')} Gave up after {_ago(waited)}: not started."
                )
                raise GaveUpError(msg)
            if now - last_said >= REPEAT_NOTICE:
                _say(_waiting_line(found, time.time(), waited=waited, first=not said))
                last_said, said = now, True
            time.sleep(POLL if deadline is None else max(0.0, min(POLL, deadline - now)))
    finally:
        if waiter is not None:
            waiter.leave()


def _exec(argv: list[str], env: dict[str, str], slot: Slot | None) -> None:
    """Become `argv`: its environment gets the slot's marker, its signals the defaults again."""
    if slot is not None:
        env = {**env, MARKER: slot.marker}
    # Python ignores these two; an exec'd program would inherit that, unlike one a shell started.
    for number in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(number, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvpe(argv[0], argv, env)
    except FileNotFoundError:
        _say(f"ccs heavy: {argv[0]}: command not found")
        sys.exit(EXIT_NOT_FOUND)
    except OSError as error:
        _say(f"ccs heavy: {argv[0]}: {error.strerror or error}")
        sys.exit(EXIT_NOT_EXECUTABLE)


def launch(argv: list[str], *, max_wait: float | None = None) -> None:
    """Wait for a slot, then become `argv`. Returns only through `sys.exit`."""
    env = ambient_env()
    slot: Slot | None = None
    try:
        slot = acquire(argv, max_wait, Path.home(), env)
    except GaveUpError as stop:
        _say(f"ccs heavy: {stop}")
        sys.exit(EXIT_TIMEOUT)
    except KeyboardInterrupt:
        _say("ccs heavy: interrupted while waiting; the command did not start.")
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # end as a signalled process, as a shell reads
        os.kill(os.getpid(), signal.SIGINT)
        sys.exit(130)  # unreachable unless the signal is blocked
    except Exception as error:  # ruff: ignore[blind-except] the queue's own fault never blocks a command
        _say(f"ccs heavy: the queue is not working ({error}); running without it.")
    _exec(argv, env, slot)


@dataclass(frozen=True)
class Parsed:
    command: list[str]
    max_wait: float | None
    as_json: bool


def parse(args: list[str]) -> Parsed:
    """`[--max-wait S] [--json] [--] COMMAND…`: options end at `--` or the first other word."""
    max_wait: float | None = None
    as_json = False
    at = 0
    while at < len(args):
        word = args[at]
        if word == "--":
            at += 1
            break
        if not word.startswith("-") or word == "-":
            break
        if word == "--json":
            as_json = True
        elif word == "--max-wait" or word.startswith("--max-wait="):
            value = word.partition("=")[2] if "=" in word else None
            if value is None:
                at += 1
                value = args[at] if at < len(args) else ""
            try:
                max_wait = float(value)
            except ValueError:
                max_wait = -1.0
            if max_wait < 0:
                _usage_error(f"--max-wait needs a number of seconds, not {value!r}")
        elif word in {"-h", "--help"}:
            sys.stdout.write(USAGE)
            sys.exit(0)
        else:
            _usage_error(f"no such option: {word}")
        at += 1
    return Parsed(args[at:], max_wait, as_json)


def _usage_error(text: str) -> None:
    _say(f"ccs heavy: {text}\n{USAGE}".rstrip())
    sys.exit(EXIT_USAGE)


def show(*, as_json: bool) -> None:
    """The listing `ccs heavy` prints with no command."""
    home = Path.home()
    try:
        slots = _Config.load(home).slots
    except Exception as error:  # ruff: ignore[blind-except] the listing still shows
        _say(f"ccs heavy: cannot read the config ({error}); showing the slot number as unknown")
        slots = 0
    seen = snapshot(home, slots=slots) or Snapshot(slots, (), ())
    sys.stdout.write(
        (json.dumps(seen.as_json(), indent=2) if as_json else render(seen, time.time())) + "\n"
    )


def main(args: Iterable[str]) -> None:
    """`ccs heavy …`: the whole command. Used by `ccs` before anything else is set up."""
    parsed = parse(list(args))
    if parsed.command:
        launch(parsed.command, max_wait=parsed.max_wait)
    else:
        show(as_json=parsed.as_json)
