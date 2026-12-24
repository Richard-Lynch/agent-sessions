"""`ccs heavy -- COMMAND`: run COMMAND once one of the machine's heavy-job slots is free.

The model. A slot is a small record under `~/.local/state/cc/heavy/`: the process id of the job
holding it and that process's start time, as text exactly as the system reports it. `ccs heavy`
writes the record for its own process and then *becomes* COMMAND (`exec` keeps the pid and the
start time), so the process that loads the machine is the process the record names: same exit
status, signals, terminal, input, output and folder, and nothing of ccs left running. A slot is
taken while that exact process lives and free otherwise (a missing or damaged record counts as
free); there is no lock held by the command, no inherited descriptor, no environment marker.
Every decision (count, register, take) runs under one short `queue.lock` held only by ccs itself.

Waiters are let in by arrival order: a waiter's ticket is a record of the same kind, and a job
takes a slot only when fewer live waiters are ahead of it than there are free slots. With several
free slots two waiters may therefore start in either order. A waiter that stops answering for
`WAITER_STALE` seconds (Ctrl+Z, a closed laptop) is skipped until it wakes, then keeps its place.

Nested means one of this process's ancestors is a live slot holder: it runs at once (make calling
make, a script calling `subprocess.run`). A job that has detached from the holder (a server it
started, a session started inside it) is no longer a descendant and queues like any other.

What this gives up: children that outlive the command do not hold the slot (they may still load
the machine); the limit is not exact if the state files are deleted or hand-edited (new jobs see
free slots while old ones run); a start time that cannot be read is a queue fault.

If the queue breaks in any way, ccs warns once and runs the command: it never blocks a command
because of its own fault, and needs neither the network nor a running service. The state never
holds the command line (arguments can hold secrets): only the program's name, and for `make` the
target names when every option on the line is one that can be read exactly.
"""

import contextlib
import fcntl
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_sessions.claude import process_tree
from agent_sessions.claude.process import ambient_env
from agent_sessions.claude.small_json import read_small_json
from agent_sessions.claude.terminal_text import printable
from agent_sessions.config import config_path, load_config
from agent_sessions.errors import SourceUnreadableError

EXIT_TIMEOUT = 75  # `--max-wait` ran out; the command did not start (sysexits EX_TEMPFAIL)
EXIT_USAGE = 2
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127

POLL = 0.25  # seconds between looks at the queue while waiting
HEARTBEAT = 1.0  # how often a waiter shows it is alive
WAITER_STALE = 10.0  # a waiter silent this long is skipped until it answers again
QUEUE_LOCK_WAIT = 5.0  # longer than this the queue is broken: warn and run the command
REPEAT_NOTICE = 120.0  # seconds between the repeats of the "waiting" line
RECHECK = 15.0  # a holder whose start time matched is not asked again for this long
MAX_PID = 1 << 22  # the largest pid any supported system hands out
MAX_RECORD = 64 * 1024
MAX_SHOWN = 60  # characters of a name shown on other people's terminals
MAX_TARGETS = 3
ZOMBIE = "ZX"  # process states that are over: a zombie only waits for its parent to reap it
START_FIELD = 19  # `starttime` in /proc/PID/stat, counted after the command name
UNNAMED = "command"  # shown for a program name that is not a plain word
SAFE_WORD = re.compile(r"\A[A-Za-z0-9_./:+@%-]{1,100}\Z")
SAFE_TARGET = re.compile(r"\A[A-Za-z0-9_.:+@%-]{1,40}\Z")
_MAKE_SHORT_FLAG = re.compile(r"-[sknBirRweqtSO]")
_MAKE_LONG_FLAGS = re.compile(
    r"--(silent|quiet|keep-going|dry-run|just-print|no-print-directory|print-directory"
    r"|always-make|ignore-errors|no-builtin-rules|no-keep-going|output-sync)"
)
_MAKE_VALUE_OPTIONS = frozenset(
    ["-C", "-f", "-I", "-o", "-W", "--directory", "--file", "--makefile", "--include-dir"]
)
_SLOT_NAME = re.compile(r"\Aslot-(\d+)\.json\Z")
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


def say(text: str) -> None:
    """A line on stderr that can never stop or delay the command: closed, broken or full is fine.

    Under PIPE_BUF, so a pipe that is ready takes it whole in one write. The flags of the shared
    stderr are never changed. What is left: another writer can fill the pipe between the check and
    the write, and the write then waits for the reader.
    """
    data = text.encode(errors="replace")[:511] + b"\n"  # small enough to be one atomic write
    if sys.stderr is not None:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.flush()
    try:
        if select.select([], [2], [], 0)[1]:  # a full pipe would block: say nothing instead
            os.write(2, data)
    except (OSError, ValueError):
        return


# --- what is shown about a job --------------------------------------------------------------------


def tidy(text: str) -> str:
    """`text` safe to print on someone else's terminal.

    No control characters, no line breaks, one space between words, at most `MAX_SHOWN` long.
    Applied when a record is read, so an old or altered one is covered too.
    """
    return " ".join(printable(text).split())[:MAX_SHOWN]


def program_name(word: str) -> str:
    """The program's file name if the whole word `word`, as given, is plain; else `UNNAMED`.

    The raw word is judged before anything is cut from it: `TOKEN=abc/hunter2` must not become
    `hunter2`. Any `=`, space, control character or odd symbol anywhere in it means `UNNAMED`.
    """
    name = word.rsplit("/", 1)[-1]
    return name if SAFE_WORD.match(word) and "=" not in word and name else UNNAMED


@dataclass(frozen=True)
class Job:
    """A process in the queue: who it is (pid and start time) and what is shown about it."""

    pid: int
    started: str
    session: str = ""
    repo: str = ""
    worktree: str = ""
    program: str = UNNAMED
    targets: tuple[str, ...] = ()
    since: float = 0.0

    @property
    def command(self) -> str:
        return " ".join([self.program, *self.targets])

    def where(self) -> str:
        who = f'session "{self.session}"' if self.session else "no session"
        place = f"{self.repo} ({self.worktree})" if self.worktree else self.repo
        return f"{who} in {place}" if place else who

    def record(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "started": self.started,
            "session": self.session,
            "repo": self.repo,
            "worktree": self.worktree,
            "program": self.program,
            "targets": list(self.targets),
            "since": self.since,
        }

    def as_json(self) -> dict[str, object]:
        data = self.record()
        data.pop("started")
        return {**data, "command": self.command}


def job_from(raw: object) -> Job | None:
    """A `Job` from a stored record, or `None` unless every field has the right type and range."""
    if not isinstance(raw, dict):
        return None
    pid, started, since, targets = (raw.get(k) for k in ("pid", "started", "since", "targets"))
    if type(pid) is not int or not 0 < pid < MAX_PID:
        return None
    if not isinstance(started, str) or not 0 < len(started) <= MAX_SHOWN:
        return None
    if isinstance(since, bool) or not isinstance(since, int | float):
        return None
    if not math.isfinite(since) or not 0 <= since < 1 << 40:
        return None
    words = targets if isinstance(targets, list) else []

    def text(key: str) -> str:
        value = raw.get(key)
        return tidy(value) if isinstance(value, str) else ""

    program = raw.get("program")
    return Job(
        pid=pid,
        started=started,
        session=text("session"),
        repo=text("repo"),
        worktree=text("worktree"),
        program=program_name(program) if isinstance(program, str) else UNNAMED,
        targets=tuple(t for t in words if isinstance(t, str) and SAFE_TARGET.match(t)),
        since=float(since),
    )


def command_label(argv: list[str]) -> tuple[str, tuple[str, ...]]:
    """The program's name and, for make, its targets: all that is ever shown or stored.

    Targets are shown only when every option on the line is one that can be read exactly (a flag,
    or an option followed by its value); with any other option, or a word that is not plain, only
    "make" is shown. `NAME=value` words are variable settings and never shown.
    """
    program = program_name(argv[0]) if argv else UNNAMED
    if program not in {"make", "gmake"}:
        return program, ()
    targets: list[str] = []
    words = iter(argv[1:])
    for word in words:
        if word == "--" or ("=" in word and not word.startswith("-")):
            continue
        if word in _MAKE_VALUE_OPTIONS:
            next(words, None)
        elif (
            _MAKE_SHORT_FLAG.fullmatch(word)
            or _MAKE_LONG_FLAGS.fullmatch(word)
            or re.fullmatch(r"-[jl]\d*", word)
            or (word.startswith("--") and word.split("=", 1)[0] in _MAKE_VALUE_OPTIONS)
        ):
            continue
        elif word.startswith("-") or not SAFE_TARGET.match(word):
            return program, ()
        elif not word.isdigit():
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
    records = _read(home / ".local" / "state" / "cc" / "sessions.json", 8 << 20)
    record = records.get(uuid) if records else None
    name = record.get("name") if isinstance(record, dict) else None
    return name if isinstance(name, str) and name else uuid[:8]


def this_job(argv: list[str], home: Path, env: dict[str, str]) -> Job:
    program, targets = command_label(argv)
    try:
        repo, worktree = repo_of(Path.cwd())
    except OSError:
        repo, worktree = "", ""
    me = os.getpid()
    started = started_text(me)
    if started is None:
        msg = "cannot find this process's own start time"
        raise QueueFaultError(msg)
    return Job(
        pid=me,
        started=started,
        session=_session_name(home, env),
        repo=repo,
        worktree=worktree,
        program=program,
        targets=targets,
        since=time.time(),
    )


# --- who is alive ---------------------------------------------------------------------------------


def _proc_available() -> bool:
    return Path("/proc/self/stat").exists()


def started_text(pid: int) -> str | None:
    """`pid`'s start time as text exactly as the system reports it; `None` if no such process.

    Never parsed or converted, only compared for equality, so a different `TZ` or locale in the
    reader cannot change it: Linux gives the kernel's tick count, elsewhere `ps` runs with `TZ=UTC`
    and `LC_ALL=C`.

    Raises:
        QueueFaultError: it cannot be read.
    """
    if _proc_available():
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            return None if fields[0] in ZOMBIE else f"proc:{fields[START_FIELD]}"
        except FileNotFoundError:
            return None
        except (OSError, IndexError) as error:
            msg = f"cannot read the start time of process {pid}: {error}"
            raise QueueFaultError(msg) from error
    ps = shutil.which("ps")
    if ps is None:
        msg = "cannot read process start times: no `ps` on PATH"
        raise QueueFaultError(msg)
    try:
        done = subprocess.run(
            [ps, "-o", "lstart=,stat=", "-p", str(pid)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            env={"TZ": "UTC", "LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        msg = f"cannot read the start time of process {pid}: {error}"
        raise QueueFaultError(msg) from error
    words = done.stdout.split()
    if done.returncode == 0 and len(words) > 1:
        # The state comes last and changes (S, then Z), so it is not part of the start time.
        return None if words[-1][0] in ZOMBIE else f"ps:{' '.join(words[:-1])}"
    if done.returncode == 1 and not words and not done.stderr.strip() and not _pid_exists(pid):
        return None
    msg = f"`ps` cannot give the start time of process {pid} (exit {done.returncode})"
    raise QueueFaultError(msg)


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass
class Liveness:
    """Whether a recorded job is still that very process.

    Without `exact`, only that its pid exists: for a listing that must stay cheap and cannot fail.
    """

    exact: bool = True
    verified: dict[tuple[int, str], float] = field(default_factory=dict)

    def alive(self, job: Job) -> bool:
        if not _pid_exists(job.pid):
            return False
        if not self.exact:
            return True
        key, now = (job.pid, job.started), time.monotonic()
        if now - self.verified.get(key, -RECHECK) < RECHECK:
            return True
        if started_text(job.pid) != job.started:
            return False
        self.verified[key] = now
        return True


# --- the state folder -----------------------------------------------------------------------------


def state_dir(home: Path) -> Path:
    return home / ".local" / "state" / "cc" / "heavy"


def check_dir(directory: Path, *, create: bool) -> bool:
    """Whether the folder can be used: a real folder (not a link) owned by this user.

    Raises:
        QueueFaultError: it exists but is not safe to use.
    """
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        found = directory.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid():
        msg = f"{directory} is a link or not owned by you: not used"
        raise QueueFaultError(msg)
    if found.st_mode & 0o077:
        directory.chmod(0o700)
    return True


@contextmanager
def _queue_lock(directory: Path) -> Generator[None]:
    check_dir(directory, create=True)
    fd = os.open(directory / "queue.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + QUEUE_LOCK_WAIT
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


def _read(path: Path, limit: int = MAX_RECORD) -> dict[str, object] | None:
    """A JSON object from a small regular file, else `None` (missing, damaged, a link, too big)."""
    if path.is_symlink():  # `read_small_json` follows links and never blocks on a pipe
        return None
    data = read_small_json(path, limit)
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict[str, object]) -> None:
    """Replace `path` with `data` in one step, readable by this user only."""
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(data))
    temp.replace(path)


def _names(directory: Path, pattern: re.Pattern[str]) -> list[tuple[int, Path]]:
    try:
        entries = [(m, entry) for entry in directory.iterdir() if (m := pattern.match(entry.name))]
    except OSError:
        return []
    return sorted((int(m.group(1)), entry) for m, entry in entries)


def slot_jobs(directory: Path, live: Liveness) -> dict[int, Job]:
    """The jobs holding slots now, by slot number; any record whose process is gone is ignored."""
    return {
        index: job
        for index, path in _names(directory, _SLOT_NAME)
        if (job := job_from(_read(path))) is not None and live.alive(job)
    }


@dataclass(frozen=True)
class Place:
    ticket: int
    job: Job
    stalled: bool


def line_up(directory: Path, live: Liveness, *, prune: bool) -> list[Place]:
    """The live waiters, oldest ticket first. With `prune`, a dead waiter's record is removed."""
    places: list[Place] = []
    for ticket, path in _names(directory, _WAIT_NAME):
        job = job_from(_read(path))
        if job is None or not live.alive(job):
            if prune:
                path.unlink(missing_ok=True)
            continue
        try:
            silent = time.time() - path.stat().st_mtime
        except OSError:
            continue
        places.append(Place(ticket, job, stalled=silent > WAITER_STALE))
    return places


# --- the queue ------------------------------------------------------------------------------------


@dataclass
class Config:
    """`[heavy] slots`, re-read when the file changes, so a change applies to a running queue."""

    home: Path
    slots: int
    stamp: int = -1

    @classmethod
    def load(cls, home: Path) -> "Config":
        loaded = cls(home, 1)
        loaded.stamp = loaded._stamp()  # before the read: an edit in between is seen next time
        loaded.slots = load_config(home).heavy.slots
        return loaded

    def _stamp(self) -> int:
        try:
            return config_path(self.home).stat().st_mtime_ns
        except OSError:
            return 0

    def refresh(self) -> None:
        stamp = self._stamp()
        if stamp != self.stamp:
            self.stamp = stamp  # taken before the read, as in `load`
            with contextlib.suppress(Exception):  # a bad edit keeps the last good number
                self.slots = load_config(self.home).heavy.slots


@dataclass(frozen=True)
class Waiting:
    """What a waiter saw on its last look: who holds the slots and how many wait before it."""

    holders: list[Job]
    slots: int
    ahead: int


class Turn:
    """One job's place in the queue: look, take a slot when its turn has come, or wait."""

    def __init__(self, directory: Path, config: Config, job: Job, live: Liveness) -> None:
        self.directory, self.config, self.job, self.live = directory, config, job, live
        self.ticket: int | None = None
        self.beat = time.monotonic()

    @property
    def path(self) -> Path:
        return self.directory / f"wait-{self.ticket:020d}.json"

    def leave(self) -> None:
        if self.ticket is not None:
            self.path.unlink(missing_ok=True)
            self.ticket = None

    def _register(self) -> None:
        numbers = [number for number, _ in _names(self.directory, _WAIT_NAME)]
        self.ticket = max(time.time_ns(), max(numbers, default=0) + 1)
        _write(self.path, self.job.record())

    def look(self) -> Waiting | None:
        """One look under the queue lock; `None` when this job now holds a slot."""
        with _queue_lock(self.directory):
            self.config.refresh()
            holders = slot_jobs(self.directory, self.live)
            for index, path in _names(self.directory, _SLOT_NAME):
                if index not in holders and index >= self.config.slots:
                    path.unlink(missing_ok=True)  # tidied away; below the number they are reused
            line = line_up(self.directory, self.live, prune=True)
            mine = self.ticket
            if mine is not None and not self.path.exists():
                self.ticket = mine = None  # the folder was cleared: back of the line
            ahead = sum(1 for p in line if not p.stalled and (mine is None or p.ticket < mine))
            slots = self.config.slots
            free = [i for i in range(slots) if i not in holders]
            if free and ahead < slots - len(holders):
                self.leave()
                _write(
                    self.directory / f"slot-{free[0]}.json",
                    replace(self.job, since=time.time()).record(),
                )
                return None
            if mine is None:
                self._register()
            elif time.monotonic() - self.beat >= HEARTBEAT:
                self.beat = time.monotonic()
                os.utime(self.path)
            return Waiting(list(holders.values()), slots, ahead)


def _ancestors() -> set[int]:
    """The pids of this process's ancestors, from /proc where there is one, else from `ps`."""
    if _proc_available():
        found: set[int] = set()
        pid = os.getpid()
        while pid > 1 and pid not in found:
            try:
                fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1]
                pid = int(fields.split()[1])
            except (OSError, IndexError, ValueError) as error:
                msg = f"cannot read the process tree: {error}"
                raise QueueFaultError(msg) from error
            found.add(pid)
        return found
    try:
        table = process_tree.read_process_table()
    except SourceUnreadableError as error:
        msg = f"cannot read the process table: {error}"
        raise QueueFaultError(msg) from error
    return {p.pid for p in table.ancestors(os.getpid())}


def _inside_a_holder(directory: Path, live: Liveness) -> bool:
    """Whether an ancestor of this process is a live slot holder (make calling make)."""
    holders = slot_jobs(directory, live)
    if not holders:
        return False
    ancestors = _ancestors()
    return any(job.pid in ancestors for job in holders.values())


# --- showing --------------------------------------------------------------------------------------


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, rest = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {rest:02d}s" if minutes else f"{seconds}s"


def _since(since: float, now: float) -> str:
    return f"since {time.strftime('%H:%M', time.localtime(since))} ({_ago(now - since)} ago)"


@dataclass(frozen=True)
class Snapshot:
    slots: int
    holders: tuple[tuple[int, Job], ...]
    waiters: tuple[Place, ...]

    def as_json(self) -> dict[str, object]:
        return {
            "slots": self.slots,
            "holders": [{"slot": index, **job.as_json()} for index, job in self.holders],
            "waiters": [
                {"position": n, "stalled": place.stalled, **place.job.as_json()}
                for n, place in enumerate(self.waiters, 1)
            ],
        }


def snapshot(home: Path, *, slots: int = 0, exact: bool = True) -> Snapshot:
    """Who holds the slots and who waits, read without changing anything."""
    directory = state_dir(home)
    live = Liveness(exact=exact)
    if not check_dir(directory, create=False):
        return Snapshot(slots, (), ())
    holders = tuple(sorted(slot_jobs(directory, live).items()))
    return Snapshot(slots, holders, tuple(line_up(directory, live, prune=False)))


def dashboard_line(home: Path) -> str:
    """The one line `ccs list` shows when something holds a slot or waits; "" otherwise.

    It can never fail: whatever is wrong with the state, `ccs list` goes on without the line.
    """
    try:
        seen = snapshot(home, exact=False)
        if not seen.holders and not seen.waiters:
            return ""
        names = ", ".join(job.command for _, job in seen.holders)
        waiting = f", {len(seen.waiters)} waiting" if seen.waiters else ""
        running = f"{len(seen.holders)} running" + (f" ({names})" if names else "")
    except Exception:  # ruff: ignore[blind-except] a heavy-state fault must not break `ccs list`
        return ""
    return f"heavy jobs: {running}{waiting} (ccs heavy)"


def render(seen: Snapshot, now: float) -> str:
    lines = [f"slots: {len(seen.holders)} of {seen.slots} in use"]
    if not seen.holders and not seen.waiters:
        lines.append("nothing is running or waiting")
    for index, job in seen.holders:
        who = f"{job.where()}: {job.command}, {_since(job.since, now)}, pid {job.pid}"
        lines.append(f"  running  slot {index}  {who}")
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
    return f"ccs heavy: {head} ({len(seen.holders)} of {seen.slots} in use{ahead}); {by}."


# --- running --------------------------------------------------------------------------------------


def acquire(argv: list[str], max_wait: float | None, home: Path, env: dict[str, str]) -> None:
    """Return once this process holds a slot (or runs inside the job that does).

    Raises:
        GaveUpError: `max_wait` seconds passed without a slot.
        QueueFaultError: the queue cannot be used.
    """
    directory, live = state_dir(home), Liveness()
    try:
        if check_dir(directory, create=False) and _inside_a_holder(directory, live):
            return
        config = Config.load(home)
        job = this_job(argv, home, env)
        live.verified[(job.pid, job.started)] = time.monotonic()
        turn = Turn(directory, config, job, live)
    except (OSError, ValueError, SourceUnreadableError) as error:
        msg = f"cannot start: {error}"
        raise QueueFaultError(msg) from error
    started = time.monotonic()
    deadline = None if max_wait is None else started + max_wait
    last_said, said = -REPEAT_NOTICE, False
    try:
        while True:
            try:
                found = turn.look()
            except OSError as error:
                msg = f"cannot use {directory}: {error.strerror or error}"
                raise QueueFaultError(msg) from error
            if found is None:
                if said:
                    waited = _ago(time.monotonic() - started)
                    say(f"ccs heavy: a slot is free after {waited}; starting {turn.job.command}.")
                return
            now, waited = time.monotonic(), time.monotonic() - started
            if deadline is not None and now >= deadline:
                note = _waiting_line(found, time.time(), waited=waited, first=True)
                stop = (
                    f"{note.removeprefix('ccs heavy: ')} Gave up after {_ago(waited)}: not started."
                )
                raise GaveUpError(stop)
            if now - last_said >= REPEAT_NOTICE:
                say(_waiting_line(found, time.time(), waited=waited, first=not said))
                last_said, said = now, True
            time.sleep(POLL if deadline is None else max(0.0, min(POLL, deadline - now)))
    finally:
        turn.leave()


def _exec(argv: list[str], env: dict[str, str]) -> None:
    """Become `argv`, as a shell would run it.

    Python ignores SIGPIPE and SIGXFSZ from its start, so they are put back to the default: a
    caller that had deliberately ignored them loses that. The signal mask is left as it was.
    """
    for number in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(number, signal.SIG_DFL)
    with contextlib.suppress(OSError, ValueError):
        sys.stdout.flush()
    try:
        os.execvpe(argv[0], argv, env)
    except FileNotFoundError:
        say(f"ccs heavy: {program_name(argv[0])}: command not found")
        sys.exit(EXIT_NOT_FOUND)
    except OSError as error:
        say(f"ccs heavy: {program_name(argv[0])}: {error.strerror or 'cannot run'}")
        sys.exit(EXIT_NOT_EXECUTABLE)


def launch(argv: list[str], *, max_wait: float | None = None) -> None:
    """Wait for a slot, then become `argv`. Returns only through `sys.exit`."""
    env = ambient_env()
    try:
        acquire(argv, max_wait, Path.home(), env)
    except GaveUpError as stop:
        say(f"ccs heavy: {stop}")
        sys.exit(EXIT_TIMEOUT)
    except KeyboardInterrupt:
        say("ccs heavy: interrupted while waiting; the command did not start.")
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # end as a signalled process, as a shell reads
        os.kill(os.getpid(), signal.SIGINT)
        sys.exit(130)  # unreachable unless the signal is blocked
    except Exception as error:  # ruff: ignore[blind-except] the queue's own fault never blocks a command
        say(f"ccs heavy: the queue is not working ({error}); running without it.")
    _exec(argv, env)


@dataclass(frozen=True)
class Parsed:
    command: list[str]
    max_wait: float | None
    as_json: bool


def _usage_error(text: str) -> None:
    say(f"ccs heavy: {text}")
    say("usage: ccs heavy [--max-wait SECONDS] [--] COMMAND [ARG...] (see ccs heavy --help)")
    sys.exit(EXIT_USAGE)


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
            if "=" in word:
                value = word.partition("=")[2]
            else:
                at += 1
                value = args[at] if at < len(args) else ""
            try:
                max_wait = float(value)
            except ValueError:
                max_wait = -1.0
            if not 0 <= max_wait < math.inf:
                _usage_error("--max-wait needs a number of seconds")
        elif word in {"-h", "--help"}:
            sys.stdout.write(USAGE)
            sys.exit(0)
        else:
            _usage_error("no such option")
        at += 1
    return Parsed(args[at:], max_wait, as_json)


def show(*, as_json: bool) -> None:
    """The listing `ccs heavy` prints with no command."""
    home = Path.home()
    try:
        slots = Config.load(home).slots
    except Exception as error:  # ruff: ignore[blind-except] the listing still shows
        say(f"ccs heavy: cannot read the config ({error}); the slot number is unknown")
        slots = 0
    try:
        seen = snapshot(home, slots=slots)
    except QueueFaultError as error:
        say(f"ccs heavy: {error}")
        seen = Snapshot(slots, (), ())
    out = json.dumps(seen.as_json(), indent=2) if as_json else render(seen, time.time())
    sys.stdout.write(out + "\n")


def main(args: Iterable[str]) -> None:
    """`ccs heavy …`: the whole command. Used by `ccs` before anything else is set up."""
    parsed = parse(list(args))
    if parsed.command:
        launch(parsed.command, max_wait=parsed.max_wait)
    else:
        show(as_json=parsed.as_json)
