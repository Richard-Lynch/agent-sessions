"""Run an attach client in the foreground of this terminal, as a shell runs a job (issue #62).

The client gets its own process group and the terminal, so a Ctrl+C or Ctrl+Z the terminal turns
into a signal reaches only the client: ccs can neither die of that SIGINT nor be suspended with it.
A client that suspends itself (Ctrl+Z in Claude's own agents view) is ended, not left stopped: only
that client ends, and the session it was attached to keeps running.
"""

import contextlib
import os
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Generator

SUSPENDED = -signal.SIGTSTP
"""The status of a client that suspended itself and was ended by ccs (as a signal death)."""

CTRL_C_GRACE = 0.5  # seconds after a Ctrl+C exit in which more Ctrl+C is swallowed
END_WAIT = 3.0  # seconds a suspended client gets to exit on SIGTERM before SIGKILL
_POLL = 0.05
_IGNORED = (signal.SIGINT, signal.SIGQUIT)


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


def _give_terminal(fd: int, pgrp: int) -> None:
    with contextlib.suppress(OSError):  # the group is gone: nothing to hand over
        os.tcsetpgrp(fd, pgrp)


def _end(pid: int) -> int:
    """End a stopped client: SIGTERM and SIGCONT, then SIGKILL after `END_WAIT`; its status."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
        os.kill(pid, signal.SIGCONT)
    deadline = time.monotonic() + END_WAIT
    while True:
        done, status = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
        if done and not os.WIFSTOPPED(status):
            return os.waitstatus_to_exitcode(status)
        if done or time.monotonic() >= deadline:  # stopped again, or ignoring SIGTERM
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
                os.kill(pid, signal.SIGCONT)
            os.waitpid(pid, 0)
            return -signal.SIGKILL
        time.sleep(_POLL)


def _wait_foreground(pid: int, fd: int) -> int:
    """Wait for the client that owns the terminal; a suspended one is ended (`SUSPENDED`)."""
    while True:
        _, status = os.waitpid(pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            return os.waitstatus_to_exitcode(status)
        if os.WSTOPSIG(status) in (signal.SIGTTIN, signal.SIGTTOU):
            # It touched the terminal before it was handed over: hand it over and go on.
            _give_terminal(fd, pid)
            os.kill(pid, signal.SIGCONT)
            continue
        _give_terminal(fd, os.getpgrp())
        _end(pid)
        return SUSPENDED


def run(argv: list[str], env: dict[str, str] | None) -> int:
    """Run `argv` in this terminal until it ends; its exit status (`-N`: killed by signal N).

    With a terminal ccs owns, the client runs as a foreground job of its own (`SUSPENDED` when it
    suspended itself and was ended); without one, as a plain child in ccs's group. Either way ccs
    ignores Ctrl+C and Ctrl+Backslash while it runs (set after the start, so the client keeps the
    default handlers) and gets the terminal and its modes back after.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    fd = _foreground_tty()
    if fd is None:
        child = subprocess.Popen(argv, env=env)
        with _ignoring(_IGNORED):
            return child.wait()
    modes = None
    with contextlib.suppress(termios.error):
        modes = termios.tcgetattr(fd)
    child = subprocess.Popen(argv, env=env, process_group=0)
    _give_terminal(fd, child.pid)
    with _ignoring((*_IGNORED, signal.SIGTTOU)):  # SIGTTOU: taking the terminal back
        try:
            child.returncode = _wait_foreground(child.pid, fd)
        finally:
            _give_terminal(fd, os.getpgrp())
            if modes is not None:
                with contextlib.suppress(termios.error):
                    termios.tcsetattr(fd, termios.TCSADRAIN, modes)
    return child.returncode


def discard_typed_input(grace: float = CTRL_C_GRACE) -> None:
    """Swallow the rest of a Ctrl+C burst before the next screen.

    The client is gone and ccs has the terminal again, so a Ctrl+C still being typed would now
    kill ccs or close the agents view: for `grace` seconds ccs ignores SIGINT, then it drops the
    keys still queued on the terminal.
    """
    with _ignoring((signal.SIGINT,)):
        time.sleep(grace)
        fd = _foreground_tty()
        if fd is not None:
            with contextlib.suppress(termios.error):
                termios.tcflush(fd, termios.TCIFLUSH)
