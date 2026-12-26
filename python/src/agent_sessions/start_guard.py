"""What a start has made so far, and the signals that cancel it (issue 316).

A person at a terminal who cancels `ccs new`, `ccs resume` or bare `ccs` before they are attached
(Ctrl+C, or closing the terminal) expects the start to be undone. This module is the one place
that owns "what this command has started so far": the start's code notes each thing into the
`Ledger` of the command, before it does it (a record about to be written, a pane about to be made,
`claude --bg` about to run), and an interrupt, which can land on any line, unwinds to the command
and `start_undo` undoes exactly what the ledger names, after looking at what really exists. Noting
first means no line has a window in which a thing exists that the ledger does not know of.

Only the CLI's commands install a ledger (`start_undo.cancellable`); every other caller (the MCP
server, crew, the supervisor, keepalive, `move`, `adopt`, `restart`) has none, and every `note_*`
here is then a no-op.

Hand-over to the attach client (`foreground.run`) is exact: `begin_handover` makes a signal that
arrives meanwhile wait, `finish_handover` is called once the client runs and ccs has its own
handlers on, and re-sends what waited to those handlers. From then on this module does nothing.
"""

import contextlib
import contextvars
import enum
import os
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

from agent_sessions.claude.state import Session
from agent_sessions.sessions import Record

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
EXIT_HURRIED = 130  # a second Ctrl+C: out at once


class Cancelled(BaseException):
    """An interrupt arrived before the client was attached; it unwinds to the command."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class Phase(enum.Enum):
    ARMED = "armed"  # a cancel unwinds and undoes the start
    HANDING = "handing over"  # the client is being started: a signal waits
    DONE = "done"  # the client runs, or the start is over: today's behaviour
    CANCELLING = "cancelling"  # the undo runs: a second Ctrl+C ends ccs at once


@dataclass(frozen=True)
class Made:
    """A worktree and branch that did not exist before this start, and may be its own."""

    root: Path  # the checkout claude creates the worktree in
    path: Path
    branch: str


@dataclass
class Ledger:
    """What one command has started so far. Each field is set before the step it describes."""

    attach: bool  # the person is to be attached: the record carries a mark until they are
    began: float = field(default_factory=time.time)
    phase: Phase = Phase.ARMED
    signum: int = 0  # the interrupt that cancelled the start
    pending: int = 0  # one that arrived while the client was being started
    backend: str = ""
    account: str = ""
    name: str = ""
    work_dir: Path | None = None
    uuid: str = ""
    resuming: bool = False  # the conversation existed: it goes back to stopped, never deleted
    minted: bool = False  # this command made the conversation id up (a new tmux session)
    record_touched: bool = False  # sessions.json may hold a record this command wrote
    prior_known: bool = False
    prior: Record | None = None  # the record before this command, for a resume
    panes_before: frozenset[str] = frozenset()  # a resume: the dead panes already there
    pane_tried: bool = False
    files: list[Path] = field(default_factory=list)
    bg_tried: bool = False  # `claude --bg` may have started a job
    job_id: str = ""  # the id claude printed
    jobs_before: frozenset[str] = frozenset()  # a resume: the jobs of the conversation already
    worktree: Made | None = None
    cleared: Callable[[], None] = lambda: None  # takes the mark out of the record

    def stop_hint(self) -> str:
        """The command that stops what this start may have left running."""
        if self.uuid:
            return f"ccs stop {self.uuid}"
        if self.name:
            return f"ccs ls (look for {self.name}), then ccs stop <its id>"
        return "ccs ls"

    def started_anything(self) -> bool:
        return bool(
            self.uuid or self.record_touched or self.pane_tried or self.bg_tried or self.job_id
        )


_current: contextvars.ContextVar[Ledger | None] = contextvars.ContextVar(
    "start_ledger", default=None
)


def current() -> Ledger | None:
    return _current.get()


def say(text: str) -> None:
    """One line on stderr; a terminal that is gone (SIGHUP) never stops the clean-up."""
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(text + "\n")
        sys.stderr.flush()


def leave(code: int) -> None:
    """End ccs now, with no unwinding (a test replaces this)."""
    os._exit(code)


def _hurry(ledger: Ledger) -> None:
    say(f"cancelled again: it may still be running. Stop it with: {ledger.stop_hint()}")
    leave(EXIT_HURRIED)


class Handlers:
    """The signal handlers of one guarded command; `restore` puts the old ones back."""

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.original = {sig: signal.getsignal(sig) for sig in SIGNALS}

    def install(self) -> None:
        for sig in SIGNALS:
            signal.signal(sig, self.handle)

    def restore(self) -> None:
        for sig, old in self.original.items():
            signal.signal(sig, old)

    def handle(self, signum: int, frame: FrameType | None) -> None:
        ledger = self.ledger
        if ledger.phase is Phase.DONE:  # not ours any more: what was there before decides
            old = self.original[signal.Signals(signum)]
            signal.signal(signum, old)
            if callable(old):
                old(signum, frame)
            else:
                os.kill(os.getpid(), signum)
            return
        if ledger.phase is Phase.HANDING:
            ledger.pending = ledger.pending or signum
            return
        if ledger.phase is Phase.CANCELLING:
            if signum == signal.SIGINT:
                _hurry(ledger)
            return  # a hang-up or terminate while the clean-up runs: it finishes first
        ledger.signum = signum
        ledger.phase = Phase.CANCELLING
        raise Cancelled(signum)


def install(ledger: Ledger) -> tuple[Handlers, contextvars.Token[Ledger | None]]:
    handlers = Handlers(ledger)
    handlers.install()
    return handlers, _current.set(ledger)


def uninstall(handlers: Handlers, token: contextvars.Token[Ledger | None]) -> None:
    handlers.restore()
    _current.reset(token)


# --- the hand-over to the attach client -------------------------------------------------------


def begin_handover() -> bool:
    """Called just before the client is started: a signal now waits. False: nothing to hand over."""
    ledger = current()
    if ledger is None or ledger.phase is not Phase.ARMED:
        return False
    ledger.phase = Phase.HANDING
    return True


def abort_handover() -> None:
    """The client could not be started: the start is still cancellable, and what waited cancels."""
    ledger = current()
    if ledger is None or ledger.phase is not Phase.HANDING:
        return
    ledger.phase = Phase.ARMED
    waited, ledger.pending = ledger.pending, 0
    if waited:
        os.kill(os.getpid(), waited)


def finish_handover() -> None:
    """The client runs and ccs has its own handlers: the start is over, today's rules apply.

    A signal that waited is sent again, to those handlers.
    """
    ledger = current()
    if ledger is None or ledger.phase is not Phase.HANDING:
        return
    ledger.phase = Phase.DONE
    ledger.cleared()
    waited, ledger.pending = ledger.pending, 0
    if waited:
        os.kill(os.getpid(), waited)


def release() -> None:
    """The start is over without a client (a detached start, or ccs becomes the client)."""
    ledger = current()
    if ledger is None or ledger.phase is Phase.DONE:
        return
    ledger.phase = Phase.DONE
    ledger.cleared()


# --- notes: the start's code says what it is about to do --------------------------------------


def mark() -> str:
    """The record's mark for a start the person is to attach to; "" when there is none."""
    ledger = current()
    if ledger is None or not ledger.attach:
        return ""
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Launched:
    """What a launch is, as `core` plans it: told before anything is made."""

    backend: str
    account: str
    name: str
    work_dir: Path
    uuid: str  # a resume's conversation; "" for a new one (and a fork's copy)
    worktree: Made | None
    jobs_before: frozenset[str] = frozenset()  # a resume: the jobs of the conversation already
    resuming: bool = False


def note_launch(launched: Launched) -> None:
    ledger = current()
    if ledger is None:
        return
    ledger.backend, ledger.account, ledger.name = (
        launched.backend,
        launched.account,
        launched.name,
    )
    ledger.work_dir, ledger.uuid, ledger.worktree = (
        launched.work_dir,
        launched.uuid,
        launched.worktree,
    )
    ledger.jobs_before, ledger.resuming = launched.jobs_before, launched.resuming


def note_conversation(uuid: str, *, minted: bool) -> None:
    ledger = current()
    if ledger is not None:
        ledger.uuid, ledger.minted = uuid, minted


def note_record(prior: Record | None, *, known: bool) -> None:
    """The record is about to be written; `prior` is what was there (kept from the first write)."""
    ledger = current()
    if ledger is None:
        return
    if not ledger.record_touched:
        ledger.prior, ledger.prior_known = prior, known
    ledger.record_touched = True


def note_file(path: Path) -> None:
    ledger = current()
    if ledger is not None and path not in ledger.files:
        ledger.files.append(path)


def note_pane(dead_before: frozenset[str]) -> None:
    ledger = current()
    if ledger is not None:
        ledger.pane_tried, ledger.panes_before = True, dead_before


def note_bg_asked() -> None:
    ledger = current()
    if ledger is not None:
        ledger.bg_tried = True


def note_job(job_id: str, session: Session | None = None) -> None:
    """Claude printed the job's id, or listed the session: from now on it is named for sure."""
    ledger = current()
    if ledger is None:
        return
    ledger.job_id = job_id or ledger.job_id
    if session is not None and session.session_id and not ledger.uuid:
        ledger.uuid = session.session_id
