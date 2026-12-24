"""Where an interactive session runs, from the process tree alone (spec §6, D6 amended).

Never from environment variables: VS Code passes `TMUX` and `ITERM_SESSION_ID` down to its
terminals when it was started from a tmux shell, which is what misled an earlier design. `ps -o
pid=,ppid=,comm=` exists on macOS and Linux alike; macOS prints `comm` as a full path, so the base
name decides. A pid's start time (`lstart`) is what lets a destructive action prove it is still
talking to the process it read.
"""

import itertools
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

from agent_sessions.errors import SourceUnreadableError

PS_TIMEOUT = 5.0
_PS_COLUMNS = 3  # pid, ppid, comm
BACKGROUND = "background"
UNKNOWN_EXTERNAL = "Unknown (external)"
# Terminal programs, by the base name of their `comm`, in the order the spec names them.
TERMINALS: tuple[tuple[str, str], ...] = (
    ("Code Helper", "VS Code (external)"),
    ("Code", "VS Code (external)"),
    ("iTerm2", "iTerm (external)"),
    ("Terminal", "Terminal (external)"),
    ("ghostty", "ghostty (external)"),
    ("wezterm-gui", "wezterm (external)"),
)


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    comm: str  # base name


@dataclass(frozen=True)
class ProcessTable:
    """A snapshot of every process: pid → (ppid, comm)."""

    processes: dict[int, Process]

    def ancestors(self, pid: int) -> list[Process]:
        """The pid's parent, grandparent… up to init (never the pid itself; cycles stop it)."""
        chain: list[Process] = []
        seen = {pid}
        current = self.processes.get(pid)
        while current is not None and current.ppid not in seen and current.ppid in self.processes:
            seen.add(current.ppid)
            current = self.processes[current.ppid]
            chain.append(current)
        return chain

    def place(self, pid: int, pane_pids: dict[int, str]) -> str:
        """Spec §6 placement: a legacy tmux pane, a known terminal, or `Unknown (external)`.

        `pane_pids` maps a tmux pane's pid to its server name.
        """
        chain = self.ancestors(pid)
        # The pane's own pid counts too: `exec claude` makes the session the pane's program.
        for candidate in (pid, *(process.pid for process in chain)):
            if candidate in pane_pids:
                return f"tmux:{pane_pids[candidate]} (legacy)"
        for process in chain:
            for comm, label in TERMINALS:
                if process.comm == comm or process.comm.startswith(f"{comm} "):
                    return label
        return UNKNOWN_EXTERNAL


def parse_ps(text: str) -> ProcessTable:
    """`ps -ax -o pid=,ppid=,comm=` output; `comm` may hold spaces: it is the rest of the line."""
    processes: dict[int, Process] = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) < _PS_COLUMNS or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        pid, ppid, comm = int(parts[0]), int(parts[1]), parts[2].strip()
        processes[pid] = Process(pid=pid, ppid=ppid, comm=PurePosixPath(comm).name or comm)
    return ProcessTable(processes)


def _run_ps(*args: str) -> "subprocess.CompletedProcess[str]":
    exe = shutil.which("ps")
    if exe is None:
        msg = "cannot read: no `ps` on PATH"
        raise SourceUnreadableError(msg)
    try:
        return subprocess.run(
            [exe, *args], capture_output=True, text=True, timeout=PS_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as error:
        msg = f"cannot read: `ps {' '.join(args)}` did not answer in {PS_TIMEOUT:g} s"
        raise SourceUnreadableError(msg) from error
    except OSError as error:
        msg = f"cannot read: `{exe}` could not be run: {error}"
        raise SourceUnreadableError(msg) from error


def _ps(*args: str) -> str:
    done = _run_ps(*args)
    if done.returncode != 0:
        msg = f"cannot read: `ps {' '.join(args)}` exited {done.returncode}: {done.stderr.strip()}"
        raise SourceUnreadableError(msg)
    return done.stdout


def read_process_table() -> ProcessTable:
    """The live process table."""
    return parse_ps(_ps("-ax", "-o", "pid=,ppid=,comm="))


def start_time(pid: int) -> str | None:
    """The process's start time as `ps` prints it, or None when there is no such process."""
    try:
        text = _ps("-o", "lstart=", "-p", str(pid)).strip()
    except SourceUnreadableError:
        return None
    return text or None


def started_at(pid: int) -> str | None:
    """`pid`'s start time, None when no process has that pid. Fails closed, unlike `start_time`.

    `ps -p` exits 1 and prints nothing for a pid with no process; anything else it cannot answer
    raises SourceUnreadableError, so "cannot tell" is never read as "gone" (issue #13 §2).
    """
    done = _run_ps("-o", "lstart=", "-p", str(pid))
    text = done.stdout.strip()
    if done.returncode == 0 and text:
        return text
    if done.returncode == 1 and not text and not done.stderr.strip():
        return None
    msg = f"cannot read: `ps -p {pid}` exited {done.returncode}: {done.stderr.strip()}"
    raise SourceUnreadableError(msg)


def running(pid: int, started: str | None = None) -> bool:
    """Whether `pid` runs (with `started`, as the process that started then). Fails closed."""
    now = started_at(pid)
    return now is not None and (started is None or now == started)


def state(pid: int) -> str:
    """`ps`'s STAT for `pid` (`T` when stopped by a signal); "" when unreadable or gone."""
    try:
        return _ps("-o", "stat=", "-p", str(pid)).strip()
    except SourceUnreadableError:
        return ""


POLL_FIRST = 0.2  # seconds before the second look at a process that is going away
POLL_GROWTH = 1.5
POLL_CAP = 0.5


def wait_gone(
    pid: int, started: str | None, *, wait: float, sleep: Callable[[float], None] = time.sleep
) -> bool:
    """Poll until `pid` (started at `started`) no longer runs; False when `wait` ran out first.

    Each look is a `ps`. The gap between looks grows from `POLL_FIRST` to `POLL_CAP`, so a process
    that takes seconds to exit is looked at a handful of times, and one that exits at once is
    seen to have gone within the first gap.
    """
    deadline = time.monotonic() + wait
    gap = POLL_FIRST
    while running(pid, started):
        if time.monotonic() >= deadline:
            return False
        sleep(gap)
        gap = min(gap * POLL_GROWTH, POLL_CAP)
    return True


_CLAUDE_SCRIPT = "/@anthropic-ai/claude-code/cli.js"  # an npm install's entry, run by node/bun


def _is_claude(word: str) -> bool:
    return PurePosixPath(word).name == "claude" or word.endswith(_CLAUDE_SCRIPT)


def attach_target(args: str) -> str | None:
    """The target of a `claude attach <id|name>` command line; None for any other command.

    `attach` must follow (past any flags) a word that is claude: `argv[0]`, or the script that
    node or bun runs (`node …/@anthropic-ai/claude-code/cli.js attach <id>`). A command that only
    contains the word (`tmux attach`, `vim claude attach.md`) is not a client.
    """
    words = args.split()
    for at, word in enumerate(words):
        if not _is_claude(word):
            continue
        rest = list(itertools.dropwhile(lambda w: w.startswith("-"), words[at + 1 :]))
        if rest[:1] == ["attach"]:
            return " ".join(rest[1:]).strip("'\"")
    return None


def attach_clients(
    lines: dict[int, str], helpers: frozenset[int] = frozenset()
) -> dict[str, list[int]]:
    """The pids of each `claude attach <id|name>` client in `lines` (pid → args), by target.

    `helpers` are clients ccs itself runs to type into a session: they are left out.
    """
    found: dict[str, list[int]] = {}
    for pid, args in lines.items():
        target = None if pid in helpers else attach_target(args)
        if target is not None:
            found.setdefault(target, []).append(pid)
    return found


def client_where(place: str) -> str:
    """Where an attach client runs (`iTerm`, `tmux:cc`, `Unknown`), from its `place`.

    `(external)` and `(legacy)` are dropped: they describe a session, not a terminal looking at one.
    """
    return place.removesuffix(" (external)").removesuffix(" (legacy)")


def client_label(where: str) -> str:
    """The ATTACHED column's short form of `client_where`: `iterm`, `vscode`, `tmux:cc`, `?`."""
    if where == UNKNOWN_EXTERNAL.removesuffix(" (external)"):
        return "?"
    if where.startswith("tmux:"):
        return where
    return where.replace(" ", "").lower()


def command_lines() -> dict[int, str]:
    """Each pid's full command line (`ps -o args=`): `doctor`'s daemon check, attach clients."""
    lines: dict[int, str] = {}
    for line in _ps("-ax", "-o", "pid=,args=").splitlines():
        parts = line.split(None, 1)
        if len(parts) == _PS_COLUMNS - 1 and parts[0].isdigit():
            lines[int(parts[0])] = parts[1].strip()
    return lines
