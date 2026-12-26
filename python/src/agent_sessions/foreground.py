"""Run an attach client in the foreground of this terminal, as a shell runs a job (issue #62).

The client gets its own process group and the terminal, so a Ctrl+C or Ctrl+Z the terminal turns
into a signal reaches only the client: ccs can neither die of that SIGINT nor be suspended with it.
A client that suspends itself (Ctrl+Z in Claude's own agents view) is ended, not left stopped: only
that client ends, and the session it was attached to keeps running. When it ends, ccs swallows the
keys still being typed (a held Ctrl+C) before it lets go of SIGINT, so none of them reach ccs or the
next screen.
"""

import contextlib
import os
import select
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Generator
from types import FrameType

from agent_sessions import start_guard

SUSPENDED = -signal.SIGTSTP
"""The status of a client that suspended itself and was ended by ccs (as a signal death)."""

END_WAIT = 3.0  # seconds a suspended client gets to exit on SIGTERM before SIGKILL
DRAIN_QUIET = 0.3  # after the client: keys are swallowed until none came for this long...
DRAIN_MAX = 3.0  # ...or for this long at most
HANDOVERS = 3  # times a client stopped on SIGTTIN/SIGTTOU is given the terminal before it is ended
_POLL = 0.05
_IGNORED = (signal.SIGINT, signal.SIGQUIT)
_FATAL = (signal.SIGTERM, signal.SIGHUP)


def left_by_ctrl_c(status: int) -> bool:
    """Whether `status` is a client that ended by Ctrl+C: killed by SIGINT, or exit 130."""
    return status in (-signal.SIGINT, 128 + signal.SIGINT)


def _foreground_tty() -> int | None:
    """Stdin's fd when it is a terminal whose foreground group is this process's; else None."""
    try:  # no stdin, a replaced one without a descriptor, or not our terminal
        fd = sys.stdin.fileno()
        if os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp():
            return fd
    except (AttributeError, OSError, ValueError):
        return None
    return None


@contextlib.contextmanager
def _ignoring(signals: tuple[signal.Signals, ...]) -> Generator[None]:
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in signals}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _exit_on(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)  # unwinds through `run`'s finally: the terminal is restored


@contextlib.contextmanager
def _exiting(signals: tuple[signal.Signals, ...]) -> Generator[None]:
    previous = {sig: signal.signal(sig, _exit_on) for sig in signals}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _give_terminal(fd: int, pgrp: int) -> bool:
    """Make `pgrp` the terminal's foreground group; False when that failed (the group is gone)."""
    try:
        os.tcsetpgrp(fd, pgrp)
    except OSError:
        return False
    return True


def _signal_group(pgrp: int, *signals: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):  # the group is gone
        for sig in signals:
            os.killpg(pgrp, sig)


def _end(pid: int) -> int:
    """End a stopped client and its group: SIGTERM and SIGCONT, SIGKILL after `END_WAIT`."""
    _signal_group(pid, signal.SIGTERM, signal.SIGCONT)
    deadline = time.monotonic() + END_WAIT
    while True:
        done, status = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
        if done and not os.WIFSTOPPED(status):
            return os.waitstatus_to_exitcode(status)
        if done or time.monotonic() >= deadline:  # stopped again, or ignoring SIGTERM
            _signal_group(pid, signal.SIGKILL, signal.SIGCONT)
            os.waitpid(pid, 0)
            return -signal.SIGKILL
        time.sleep(_POLL)


def _wait_foreground(pid: int, fd: int) -> int:
    """Wait for the client that owns the terminal; a suspended one is ended (`SUSPENDED`).

    A client stopped for touching the terminal (SIGTTIN, SIGTTOU) before it had it is given it and
    continued, up to `HANDOVERS` times; past that, or when the handover fails, it counts as
    suspended.
    """
    handovers = 0
    while True:
        _, status = os.waitpid(pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            return os.waitstatus_to_exitcode(status)
        if os.WSTOPSIG(status) in (signal.SIGTTIN, signal.SIGTTOU) and handovers < HANDOVERS:
            handovers += 1
            if _give_terminal(fd, pid):
                _signal_group(pid, signal.SIGCONT)
                continue
        _give_terminal(fd, os.getpgrp())
        _end(pid)
        return SUSPENDED


def run(argv: list[str], env: dict[str, str] | None) -> int:
    """Run `argv` in this terminal until it ends; its exit status (`-N`: killed by signal N).

    With a terminal ccs owns, the client runs as a foreground job of its own (`SUSPENDED` when it
    suspended itself and was ended); without one, as a plain child in ccs's group. Either way ccs
    ignores Ctrl+C and Ctrl+Backslash while it runs (set after the start, so the client keeps the
    default handlers). With a terminal, ccs then takes it back, swallows the keys still being typed
    (`_drain`) while SIGINT is still ignored, and restores the terminal's modes; a SIGTERM or SIGHUP
    to ccs meanwhile exits ccs (128 + N) with the terminal restored and the client's group ended.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    fd = _foreground_tty()
    # A start being cancelled before the client runs (issue 316) is undone; a signal that comes
    # while the client is started waits, and is sent again to the handlers set below.
    modes = None
    if fd is not None:
        with contextlib.suppress(termios.error):
            modes = termios.tcgetattr(fd)
    handing = start_guard.begin_handover()
    try:
        if fd is None:
            child = subprocess.Popen(argv, env=env)
        else:
            child = subprocess.Popen(argv, env=env, process_group=0)
    except BaseException:
        if handing:
            start_guard.abort_handover()
        raise
    if fd is None:
        with _ignoring(_IGNORED):
            start_guard.finish_handover()
            return child.wait()
    _give_terminal(fd, child.pid)
    # SIGTTOU: taking the terminal back, and setting its modes from the background.
    with _ignoring((*_IGNORED, signal.SIGTTOU)), _exiting(_FATAL):
        try:
            start_guard.finish_handover()  # a signal that waited arrives here, as it would later
            status = _wait_foreground(child.pid, fd)
            child.returncode = status
            _give_terminal(fd, os.getpgrp())
            _drain(fd, modes)
        except BaseException:
            if child.returncode is None:  # ccs is leaving under it: end the client's group
                _signal_group(child.pid, signal.SIGTERM, signal.SIGCONT)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=END_WAIT)
            raise
        finally:
            _give_terminal(fd, os.getpgrp())
            if modes is not None:
                with contextlib.suppress(termios.error):
                    termios.tcsetattr(fd, termios.TCSADRAIN, modes)
    return child.returncode


def _drain(fd: int, modes: list[int | list[bytes | int]] | None) -> None:
    """Swallow the keys still being typed after the client ended (a held or late Ctrl+C).

    The terminal is put in `-ISIG -ICANON`, so a Ctrl+C is a byte to read rather than a signal
    that flushes the queue unseen, and keys are read and dropped until none came for
    `DRAIN_QUIET` seconds, `DRAIN_MAX` at most; then the queue is flushed. The caller restores
    the modes.
    """
    lflag, chars = (modes[3], modes[6]) if modes is not None else (None, None)
    if modes is not None and isinstance(lflag, int) and isinstance(chars, list):
        raw = [*modes]
        raw[3] = lflag & ~(termios.ISIG | termios.ICANON)
        now = [*chars]
        now[termios.VMIN], now[termios.VTIME] = 0, 0
        raw[6] = now
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd, termios.TCSANOW, raw)
            end = time.monotonic() + DRAIN_MAX
            while (left := end - time.monotonic()) > 0:
                ready, _, _ = select.select([fd], [], [], min(DRAIN_QUIET, left))
                if not ready:
                    break
                try:
                    if not os.read(fd, 1024):
                        break
                except OSError:  # the terminal hung up
                    break
    with contextlib.suppress(termios.error):
        termios.tcflush(fd, termios.TCIFLUSH)
