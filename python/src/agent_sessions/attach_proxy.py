"""Relay a terminal to an attach client on a private pty."""

import contextlib
import fcntl
import os
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from dataclasses import dataclass
from types import FrameType

from agent_sessions import foreground
from agent_sessions.leave_keys import KeyScanner, Leave

EXIT_GRACE = 1.0  # seconds the client's last output is waited for once it has ended
MAX_PENDING = 262144
WRITE_CHUNK = 8192  # one write to the terminal, so a keystroke waits for little


@dataclass(frozen=True)
class Outcome:
    """The client's status and the requested landing point."""

    status: int
    leave: Leave


def _controlling_terminal() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _resize(terminal: int, master: int) -> None:
    with contextlib.suppress(OSError):
        size = fcntl.ioctl(terminal, termios.TIOCGWINSZ, bytes(8))
        fcntl.ioctl(master, termios.TIOCSWINSZ, size)


def _terminate(child: subprocess.Popen[bytes]) -> None:
    if child.returncode is not None:
        return
    foreground.signal_group(child.pid, signal.SIGTERM, signal.SIGCONT)
    try:
        child.wait(timeout=foreground.END_WAIT)
    except subprocess.TimeoutExpired:
        foreground.signal_group(child.pid, signal.SIGKILL, signal.SIGCONT)
        child.wait()


class _Relay:
    def __init__(
        self, terminal: int, master: int, output: int, child: subprocess.Popen[bytes]
    ) -> None:
        self.terminal = terminal
        self.master = master
        self.output = output
        self.child = child
        self.scanner = KeyScanner()
        self.exited_at: float | None = None
        self.incoming = bytearray()
        self.outgoing = bytearray()
        self.terminal_gone = False
        self.master_open = True

    def _reap(self) -> None:
        if self.child.returncode is None:
            pid, state = os.waitpid(self.child.pid, os.WNOHANG | os.WUNTRACED)
            if pid:
                if os.WIFSTOPPED(state):
                    foreground.end(self.child.pid)
                    self.child.returncode = foreground.SUSPENDED
                else:
                    self.child.returncode = os.waitstatus_to_exitcode(state)
        if self.child.returncode is not None:
            self.exited_at = self.exited_at if self.exited_at is not None else time.monotonic()
            if time.monotonic() - self.exited_at > EXIT_GRACE:
                self.master_open = False

    def _pump_in(self, data: bytes) -> None:
        if not data:
            self.terminal_gone = True
        else:
            self.incoming.extend(self.scanner.feed(data, time.monotonic()))

    def _pump_out(self, data: bytes) -> None:
        if not data:
            self.master_open = False
        else:
            self.outgoing.extend(data)

    def _read(self, fd: int) -> None:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if fd == self.terminal:
            self._pump_in(data)
        else:
            self._pump_out(data)

    def _flush(self, fd: int) -> None:
        pending = self.incoming if fd == self.master else self.outgoing
        try:
            written = os.write(fd, pending[:WRITE_CHUNK])
            del pending[:written]
        except BlockingIOError:
            pass
        except OSError:
            if fd == self.master:
                self.incoming.clear()
                self.master_open = False
            else:
                self.terminal_gone = True

    def _read_fds(self) -> list[int]:
        reads = []
        if (
            not self.terminal_gone
            and self.child.returncode is None
            and len(self.incoming) < MAX_PENDING
        ):
            reads.append(self.terminal)
        if self.master_open and len(self.outgoing) < MAX_PENDING:
            reads.append(self.master)
        return reads

    def _write_fds(self) -> list[int]:
        writes = []
        if self.incoming and self.master_open and self.child.returncode is None:
            writes.append(self.master)
        if self.outgoing and not self.terminal_gone:
            writes.append(self.output)
        return writes

    def step(self) -> bool:
        self._reap()
        if self.child.returncode is not None and not self.master_open and not self.outgoing:
            return False
        reads = self._read_fds()
        writes = self._write_fds()
        if self.terminal_gone:
            self.outgoing.clear()
            _terminate(self.child)
        readable, writable, _ = select.select(reads, writes, [], 0.05)
        for fd in readable:
            self._read(fd)
        for fd in writable:
            self._flush(fd)
        return True


def run(argv: list[str], env: dict[str, str] | None) -> Outcome:
    """Run an attach client and relay input immediately, tracking leave gestures."""
    terminal = foreground.foreground_tty()
    if terminal is None:
        return Outcome(foreground.run(argv, env), Leave.SHELL)
    sys.stdout.flush()
    sys.stderr.flush()
    output = sys.stdout.fileno()
    modes = termios.tcgetattr(terminal)
    master, slave = os.openpty()
    _resize(terminal, slave)
    try:
        child = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
            close_fds=True,
            preexec_fn=_controlling_terminal,  # ruff: ignore[subprocess-popen-preexec-fn] ccs is single-threaded here: TIOCSCTTY must run in the child after setsid
        )
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    relay = _Relay(terminal, master, output, child)
    previous_winch = signal.getsignal(signal.SIGWINCH)

    def resize(_signum: int, _frame: FrameType | None) -> None:
        _resize(terminal, master)

    try:
        with foreground.ignoring(foreground.IGNORED), foreground.exiting(foreground.FATAL):
            signal.signal(signal.SIGWINCH, resize)
            tty.setraw(terminal, termios.TCSADRAIN)  # never TCSAFLUSH: keys typed ahead are kept
            os.set_blocking(master, False)  # ours alone; terminal flags are shared, left as is
            while relay.step():
                pass
            leave = Leave.SHELL if relay.terminal_gone else relay.scanner.leave(time.monotonic())
            if not relay.terminal_gone:
                foreground.drain(terminal, modes)
            return Outcome(child.returncode if child.returncode is not None else -1, leave)
    finally:
        _terminate(child)
        signal.signal(signal.SIGWINCH, previous_winch)
        with contextlib.suppress(termios.error):
            termios.tcsetattr(terminal, termios.TCSADRAIN, modes)
        os.close(master)
