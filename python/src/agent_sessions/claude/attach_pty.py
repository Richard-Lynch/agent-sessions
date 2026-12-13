"""A private pty running `claude attach <id>`: how `send` types into a session (spec §9, S1).

The client gets a real terminal of a known size, its output is rendered into a `Screen`, text goes
in as a bracketed paste, Enter is a carriage return and Ctrl+Z detaches (the session keeps running).
Everything is bounded by a timeout; a client that never shows a prompt is reported, not waited on.
"""

import contextlib
import fcntl
import os
import select
import struct
import subprocess
import tempfile
import termios
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from agent_sessions.claude.process import clean_env
from agent_sessions.claude.screen import DEFAULT_COLUMNS, DEFAULT_LINES, Screen
from agent_sessions.errors import CcError

PASTE_START = b"\x1b[200~"
PASTE_END = b"\x1b[201~"
ENTER = b"\r"
DETACH = b"\x1a"  # Ctrl+Z
READ_CHUNK = 65536
WRITE_CHUNK = 1024
WRITE_WAIT = 10.0
DETACH_WAIT = 5.0
SETTLE = 0.2  # seconds of silence that end a frame


def helpers_dir() -> Path:
    """Where every ccs process notes the pids of its own `claude attach` clients (one file each).

    Another ccs reads it so a client ccs runs to type into a session (send, heal) is never taken
    for a terminal looking at that session (issue #58).
    """
    return Path(tempfile.gettempdir()) / f"ccs-attach-{os.getuid()}"


def helper_pids() -> frozenset[int]:
    """The pids of the `claude attach` clients ccs itself runs right now.

    A file left by a ccs that died is harmless: its pid matches no running client.
    """
    try:
        names = [entry.name for entry in helpers_dir().iterdir()]
    except OSError:
        return frozenset()
    return frozenset(int(name) for name in names if name.isdigit())


@dataclass
class Attachment:
    """One `claude attach` client on its own pty, with the screen it has drawn so far."""

    process: subprocess.Popen[bytes]
    fd: int
    screen: Screen
    received: bytearray = field(default_factory=bytearray)

    @classmethod
    def open(
        cls,
        argv: list[str],
        *,
        columns: int = DEFAULT_COLUMNS,
        lines: int = DEFAULT_LINES,
        env: dict[str, str] | None = None,
    ) -> "Attachment":
        """Start `argv` on a new pty of `columns` x `lines`; `env` defaults to `clean_env()`."""
        master, slave = os.openpty()
        os.set_blocking(master, False)  # writes are bounded by a deadline, never a hang
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
        try:
            # The filtered environment, as every other claude call: a client started from inside
            # a Claude session must not inherit that session's identity.
            process = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                close_fds=True,
                env=clean_env() if env is None else env,
            )
        finally:
            os.close(slave)
        with contextlib.suppress(OSError):  # unrecorded, it shows as attached: never a failure
            helpers_dir().mkdir(mode=0o700, exist_ok=True)
            (helpers_dir() / str(process.pid)).touch()
        return cls(process=process, fd=master, screen=Screen(columns=columns, lines=lines))

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    def pump(self, timeout: float) -> bool:
        """Read whatever the client wrote within `timeout`; True when something arrived."""
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return False
        try:
            data = os.read(self.fd, READ_CHUNK)
        except OSError:  # EIO: the client closed its side
            return False
        if not data:
            return False
        self.received.extend(data)
        self.screen.feed(data)
        return True

    def rows(self) -> list[str]:
        return self.screen.rows()

    def drain(self, quiet: float = SETTLE, deadline: float | None = None) -> None:
        """Pump until nothing arrived for `quiet` seconds, or `deadline` (monotonic) passes.

        A frame comes in several writes; a session that redraws without pause must not keep the
        caller attached past its own timeout.
        """
        while self.pump(quiet):
            if deadline is not None and time.monotonic() >= deadline:
                return

    def wait_for(self, predicate: Callable[[list[str]], bool], timeout: float) -> bool:
        """Pump until `predicate(rows)` holds on a SETTLED screen, or `timeout` passes.

        A frame arrives in several reads, so a predicate that is true on a half-drawn screen is
        re-checked once the client has gone quiet.
        """
        deadline = time.monotonic() + timeout
        while True:
            if predicate(self.rows()):
                self.drain(deadline=deadline)
                if predicate(self.rows()):
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (not self.alive and not self.pump(0.05)):
                self.drain(deadline=time.monotonic() + SETTLE * 2)
                return predicate(self.rows())
            self.pump(min(remaining, 0.25))

    def write(self, data: bytes, timeout: float = WRITE_WAIT) -> None:
        """Write all of `data`, in pieces, within `timeout`; the client's output is read meanwhile.

        A pty's input buffer is small and a stalled client would leave a blocking write hanging
        past every other deadline; a partial write is continued, a full buffer waited on briefly.
        """
        deadline = time.monotonic() + timeout
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"the attach client did not accept {len(view)} bytes within {timeout:g} s"
                raise CcError(msg)
            try:
                _, writable, _ = select.select([], [self.fd], [], min(remaining, 0.25))
                self.pump(0)  # keep reading: the client may be blocked on its own output
                if not writable:
                    continue
                written = os.write(self.fd, view[:WRITE_CHUNK])
            except BlockingIOError:
                continue
            except (OSError, ValueError) as error:
                msg = f"the attach client went away while typing: {error}"
                raise CcError(msg) from error
            view = view[written:]

    def paste(self, text: str) -> None:
        """Type `text` as one bracketed paste, so newlines do not submit it early."""
        self.write(PASTE_START + text.encode("utf-8") + PASTE_END)

    def enter(self) -> None:
        self.write(ENTER)

    def detach(self, timeout: float = DETACH_WAIT) -> int | None:
        """Ctrl+Z, then let the client exit; the session keeps running. Returns its exit status."""
        if self.alive:
            with contextlib.suppress(OSError):  # already gone: nothing to detach from
                os.write(self.fd, DETACH)
            deadline = time.monotonic() + timeout
            while self.alive and time.monotonic() < deadline:
                self.pump(0.1)
            if self.alive:
                self.process.kill()
                self.process.wait(timeout=timeout)
        os.close(self.fd)
        with contextlib.suppress(OSError):
            (helpers_dir() / str(self.process.pid)).unlink(missing_ok=True)
        return self.process.returncode
