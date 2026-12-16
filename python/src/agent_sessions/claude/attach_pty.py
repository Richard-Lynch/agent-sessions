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
import termios
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from agent_sessions.claude import process_tree
from agent_sessions.claude.process import clean_env
from agent_sessions.claude.screen import DEFAULT_COLUMNS, DEFAULT_LINES, Screen
from agent_sessions.errors import CcError, NotTypedError

PASTE_START = b"\x1b[200~"
PASTE_END = b"\x1b[201~"
ENTER = b"\r"
STASH = b"\x13"
DETACH = b"\x1a"  # Ctrl+Z
READ_CHUNK = 65536
WRITE_CHUNK = 1024
WRITE_WAIT = 10.0
DETACH_WAIT = 5.0
SETTLE = 0.2  # seconds of silence that end a frame


def helpers_dir() -> Path:
    """Where each ccs notes its own `claude attach` clients: client pid → the ccs pid that runs it.

    Another ccs reads it so a client ccs runs to type into a session (send, heal) is never taken
    for a terminal looking at that session (issue #58). It lives in ccs's own state folder, never a
    shared temp folder another user could plant files in.
    """
    return Path.home() / ".local" / "state" / "cc" / "attach"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # someone else's process: alive
        return True
    return True


def helper_pids(table: process_tree.ProcessTable | None) -> frozenset[int]:
    """The `claude attach` clients ccs itself runs right now, checked against `table`.

    An entry counts only while its ccs is alive AND is the client's parent in `table`, so a stale
    file or a reused pid never hides a real terminal. An entry whose ccs is gone is deleted.
    Without a table nothing is honoured: every client then counts as attached (the safe side).
    """
    if table is None:
        return frozenset()
    try:
        entries = list(helpers_dir().iterdir())
    except OSError:
        return frozenset()
    found: set[int] = set()
    for entry in entries:
        try:
            client, owner = int(entry.name), int(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not _alive(owner):
            with contextlib.suppress(OSError):
                entry.unlink()
            continue
        process = table.processes.get(client)
        if process is not None and process.ppid == owner:
            found.add(client)
    return frozenset(found)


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
            helpers_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
            (helpers_dir() / str(process.pid)).write_text(str(os.getpid()), encoding="utf-8")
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

        Raises:
            NotTypedError: it failed with none of `data` written.
            CcError: it failed part way.
        """
        deadline = time.monotonic() + timeout
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"the attach client did not accept {len(view)} bytes within {timeout:g} s"
                raise (NotTypedError if len(view) == len(data) else CcError)(msg)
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
                raise (NotTypedError if len(view) == len(data) else CcError)(msg) from error
            view = view[written:]

    def paste(self, text: str) -> None:
        """Type `text` as one bracketed paste, so newlines do not submit it early."""
        self.write(PASTE_START + text.encode("utf-8") + PASTE_END)

    def enter(self) -> None:
        """Press Enter; a failure is never `NotTypedError`, as the text before it was typed."""
        try:
            self.write(ENTER)
        except NotTypedError as error:
            raise CcError(str(error)) from error

    def stash(self) -> None:
        """Ctrl+S: claude puts the box's text aside, or brings it back into an empty box."""
        self.write(STASH)

    def detach(self, timeout: float = DETACH_WAIT) -> int | None:
        """Ctrl+Z, then let the client exit; the session keeps running. Returns its exit status."""
        try:
            if self.alive:
                with contextlib.suppress(OSError):  # already gone: nothing to detach from
                    os.write(self.fd, DETACH)
                deadline = time.monotonic() + timeout
                while self.alive and time.monotonic() < deadline:
                    self.pump(0.1)
        except BaseException:  # never leave a client attached; what went wrong first is reported
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self._end(timeout)
            raise
        self._end(timeout)
        return self.process.returncode

    def _end(self, timeout: float) -> None:
        """Make sure the client is gone, and drop its pty and its helper note."""
        try:
            if self.alive:
                self.process.kill()
                self.process.wait(timeout=timeout)
        finally:
            with contextlib.suppress(OSError):
                (helpers_dir() / str(self.process.pid)).unlink(missing_ok=True)
            os.close(self.fd)
