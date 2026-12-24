"""Exercise the relay through a real terminal and a private client pty."""

import contextlib
import fcntl
import os
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import types
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from agent_sessions import attach_proxy, foreground
from agent_sessions.leave_keys import Leave

HELPER = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from agent_sessions import attach_proxy
before = termios.tcgetattr(0)
result = attach_proxy.run([sys.executable, '-c', *sys.argv[1:]], None)
print('RESULT', result.status, result.leave.name, termios.tcgetattr(0) == before, flush=True)
"""
CLIENT = """
import os, tty
tty.setraw(0)
os.write(1, b'READY\\n')
data = b''
while not data.endswith(b'!'):
    data += os.read(0, 65536)
os.write(1, b'BYTES:' + data.hex().encode() + b'\\n')
"""


def _read_until(fd: int, marker: bytes) -> bytes:
    data = b""
    deadline = time.monotonic() + 15
    while marker not in data and time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if ready:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
    return data


@pytest.mark.parametrize(
    ("keys", "forwarded", "leave"),
    [
        (b"\x1b[122;6u", b"\x1b[122;5u", "VIEW"),
        (b"\x1c", b"\x1a", "VIEW"),
        (b"\x1a", b"\x1a", "SHELL"),
        (b"\x03\x1b[99;6u", b"\x03\x1b[99;5u", "VIEW"),
        (b"\x1b[99;6u", b"\x1b[99;5u", "SHELL"),
    ],
)
def test_relay(keys: bytes, forwarded: bytes, leave: str) -> None:
    master, slave = os.openpty()
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, CLIENT.replace("data.endswith(b'!')", "bool(data)")],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        assert b"READY" in _read_until(master, b"READY")
        os.write(master, keys)
        result = _read_until(master, b"True")
        assert b"BYTES:" + forwarded.hex().encode() in result
        assert f"RESULT 0 {leave} True".encode() in result
        assert helper.wait(timeout=15) == 0
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait()
        os.close(master)


def test_without_foreground_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attach_proxy.foreground, "foreground_tty", lambda: None)
    result = attach_proxy.run([sys.executable, "-c", "raise SystemExit(7)"], None)
    assert result.status == 7
    assert result.leave is Leave.SHELL


ECHO = """
import os, sys, tty
tty.setraw(0)
os.write(1, b'READY\\n')
log = open(sys.argv[1], 'ab', buffering=0)
while True:
    data = os.read(0, 65536)
    if not data or data.endswith(b'!'):
        log.write(data)
        break
    log.write(data)
"""


def _session(client: str, steps: Sequence[bytes | float], tmp_path: Path) -> tuple[str, bytes]:
    """Run `client` (it gets the log path as its argument) under the relay; type `steps`.

    Returns the helper's RESULT line and what the client logged.
    """
    log = tmp_path / "log"
    log.write_bytes(b"")
    master, slave = os.openpty()
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, client, str(log)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        assert b"READY" in _read_until(master, b"READY")
        for step in steps:
            if isinstance(step, float):
                time.sleep(step)
            else:
                os.write(master, step)
                time.sleep(0.05)
        out = _read_until(master, b"RESULT")
        helper.wait(timeout=15)
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait()
        os.close(master)
    line = next((x for x in out.decode(errors="replace").splitlines() if "RESULT" in x), "")
    return line.strip(), log.read_bytes()


def test_a_large_paste_and_typing_arrive_in_order_unchanged(tmp_path: Path) -> None:
    paste = (
        b"\x1b[200~" + b"".join(b"line %d \x1a\x03\x1c\n" % n for n in range(8000)) + b"\x1b[201~"
    )
    typed = [paste, b"abc", b"\x1b[A", b"def!"]
    line, got = _session(ECHO, typed, tmp_path)
    assert got == b"".join(typed)  # a pasted ^Z, ^C and ^\ are text, not keys
    assert "RESULT 0 SHELL" in line


def test_shift_keys_arrive_as_their_plain_twins_in_order(tmp_path: Path) -> None:
    typed = [b"a\x1b[27;6;99~b", b"\x1b[27;6;122~"]
    line, got = _session(
        ECHO.replace("data.endswith(b'!')", "data.endswith(b'122~')"), typed, tmp_path
    )
    assert got == b"a\x1b[27;5;99~b\x1b[27;5;122~"
    assert "RESULT 0 VIEW" in line  # the client ended within the window of the last key


def test_typing_after_the_key_cancels_the_view(tmp_path: Path) -> None:
    line, _ = _session(ECHO, [b"\x1b[122;6u", b"x!"], tmp_path)
    assert "RESULT 0 SHELL" in line


def test_a_client_that_ends_by_itself_lands_on_the_shell(tmp_path: Path) -> None:
    line, _ = _session(
        "import os, tty; tty.setraw(0); os.write(1, b'READY\\n'); raise SystemExit(5)",
        [0.3],
        tmp_path,
    )
    assert "RESULT 5 SHELL" in line


def test_shift_ctrl_c_twice_and_the_client_ending_is_the_view(tmp_path: Path) -> None:
    quits = (
        ECHO.replace("while True:", "seen = b''\nwhile True:")
        .replace("    log.write(data)\n    break", "    log.write(data)\n    break")
        .replace(
            "if not data or data.endswith(b'!'):",
            "seen += data\n    if not data or seen.count(b'99;5u') >= 2:",
        )
    )
    line, _ = _session(quits, [b"\x1b[99;6u", b"\x1b[99;6u"], tmp_path)
    assert "RESULT 0 VIEW" in line


def test_shift_ctrl_c_only_once_is_the_shell(tmp_path: Path) -> None:
    line, _ = _session(ECHO, [b"\x1b[99;6u", b"!"], tmp_path)
    assert "RESULT 0 SHELL" in line


STOP_CLIENT = (
    "import os, signal, tty; tty.setraw(0); os.write(1, b'READY\\n'); "
    "os.kill(os.getpid(), signal.SIGSTOP)"
)


def test_a_client_that_suspends_itself_is_ended_and_lands_on_the_shell(tmp_path: Path) -> None:
    client = STOP_CLIENT
    line, _ = _session(client, [0.3], tmp_path)
    assert f"RESULT {foreground.SUSPENDED} SHELL" in line


def test_the_terminal_hanging_up_ends_the_client_and_is_never_a_key(tmp_path: Path) -> None:
    log = tmp_path / "log"
    master, slave = os.openpty()
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, ECHO, str(log)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    assert b"READY" in _read_until(master, b"READY")
    os.write(master, b"\x1b[122;6u")  # Shift+Ctrl+Z, then the terminal goes away
    time.sleep(0.1)
    os.close(master)
    assert helper.wait(timeout=15) is not None  # it ended (no hang)


def test_the_window_size_reaches_the_client(tmp_path: Path) -> None:
    client = (
        "import fcntl, os, struct, sys, termios, tty; tty.setraw(0); os.write(1, b'READY\\n')\n"
        "os.read(0, 1)\n"
        "r = struct.unpack('HHHH', fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8)))\n"
        "open(sys.argv[1], 'w').write('%d %d' % (r[0], r[1]))\n"
    )
    log = tmp_path / "log"
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 97, 0, 0))
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, client, str(log)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        assert b"READY" in _read_until(master, b"READY")
        os.write(master, b"x")
        helper.wait(timeout=15)
    finally:
        os.close(master)
    assert log.read_text() == "31 97"


class _Typist(threading.Thread):
    """Plays the user on a pty's master side while `attach_proxy.run` runs in the test itself."""

    def __init__(self, master: int, steps: Sequence[bytes | float], then: str = "") -> None:
        super().__init__(daemon=True)
        self.master, self.steps, self.then = master, steps, then
        self.output = bytearray()

    def run(self) -> None:
        deadline = time.monotonic() + 10
        while b"READY" not in self.output and time.monotonic() < deadline:
            self.output += self._read(0.1)
        for step in self.steps:
            if isinstance(step, float):
                time.sleep(step)
                continue
            os.write(self.master, step)
            time.sleep(0.05)
        end = time.monotonic() + 6
        while time.monotonic() < end:
            data = self._read(0.1)
            if data == b"EOF":
                break
            self.output += data
            if self.then == "hangup":
                break
        if self.then == "hangup":
            os.close(self.master)

    def _read(self, timeout: float) -> bytes:
        ready, _, _ = select.select([self.master], [], [], timeout)
        if not ready:
            return b""
        try:
            return os.read(self.master, 65536) or b"EOF"
        except OSError:
            return b"EOF"


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, int]]:
    """A pty as ccs's own terminal: `run` reads and writes the slave, the test the master."""
    master, slave = os.openpty()
    out = open(slave, "w", closefd=False)  # ruff: ignore[open-file-with-context-handler] closed in the teardown below
    monkeypatch.setattr(attach_proxy.foreground, "foreground_tty", lambda: slave)
    monkeypatch.setattr(attach_proxy, "sys", types.SimpleNamespace(stdout=out, stderr=out))
    yield master, slave
    monkeypatch.undo()
    out.close()
    for fd in (slave, master):
        with contextlib.suppress(OSError):
            os.close(fd)


READY_THEN = "import os, sys, tty; tty.setraw(0); os.write(1, b'READY\\n'); "
KEYS_CLIENT = (
    READY_THEN + "d = b''\nwhile not d.endswith(b'5;122~'): d += os.read(0, 65536)\n"
    "os.write(1, b'SAW' + d.hex().encode())"
)
SIZE_CLIENT = (
    READY_THEN + "import fcntl, struct, termios; "
    "r = struct.unpack('HHHH', fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))); "
    "sys.exit(r[0] + r[1])"
)


def test_in_process_keys_in_order_and_the_view_is_chosen(terminal: tuple[int, int]) -> None:
    master, _ = terminal
    client = KEYS_CLIENT
    typist = _Typist(master, [b"ab\x1b[27;6;122~"])
    typist.start()
    outcome = attach_proxy.run([sys.executable, "-c", client], None)
    typist.join(10)
    assert outcome == attach_proxy.Outcome(0, Leave.VIEW)
    assert b"SAW" + b"ab\x1b[27;5;122~".hex().encode() in typist.output


def test_in_process_a_client_ending_by_itself_is_the_shell_with_its_status(
    terminal: tuple[int, int],
) -> None:
    master, _ = terminal
    typist = _Typist(master, [0.2])
    typist.start()
    outcome = attach_proxy.run([sys.executable, "-c", READY_THEN + "sys.exit(4)"], None)
    typist.join(10)
    assert outcome == attach_proxy.Outcome(4, Leave.SHELL)


def test_in_process_a_suspended_client_is_ended(terminal: tuple[int, int]) -> None:
    master, _ = terminal
    typist = _Typist(master, [0.2])
    typist.start()
    stop = READY_THEN + "import signal; os.kill(os.getpid(), signal.SIGSTOP)"
    outcome = attach_proxy.run([sys.executable, "-c", stop], None)
    typist.join(10)
    assert outcome == attach_proxy.Outcome(foreground.SUSPENDED, Leave.SHELL)


def test_in_process_the_terminal_going_away_ends_the_client_and_is_the_shell(
    terminal: tuple[int, int],
) -> None:
    master, _ = terminal
    typist = _Typist(master, [b"\x1b[122;6u"], then="hangup")
    typist.start()
    outcome = attach_proxy.run(
        [sys.executable, "-c", READY_THEN + "import time; time.sleep(30)"], None
    )
    typist.join(10)
    assert outcome.leave is Leave.SHELL
    assert outcome.status == -signal.SIGTERM  # ended by ccs, not left by a key


def test_in_process_a_stray_holder_of_the_pty_does_not_hang_ccs(
    terminal: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    master, _ = terminal
    monkeypatch.setattr(attach_proxy, "EXIT_GRACE", 0.3)
    typist = _Typist(master, [0.2])
    typist.start()
    stray = READY_THEN + "import subprocess; subprocess.Popen(['sleep', '5']); sys.exit(0)"
    started = time.monotonic()
    outcome = attach_proxy.run([sys.executable, "-c", stray], None)
    took = time.monotonic() - started
    typist.join(10)
    assert outcome.status == 0
    assert took < 4


def test_in_process_a_client_that_cannot_start_leaves_the_terminal_alone(
    terminal: tuple[int, int],
) -> None:
    with pytest.raises(OSError, match="No such file"):
        attach_proxy.run(["/nonexistent/client"], None)


def test_in_process_the_window_size_is_copied(terminal: tuple[int, int]) -> None:
    master, slave = terminal
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 101, 0, 0))
    typist = _Typist(master, [0.2])
    typist.start()
    size = SIZE_CLIENT
    outcome = attach_proxy.run([sys.executable, "-c", size], None)
    typist.join(10)
    assert outcome.status == 33 + 101
