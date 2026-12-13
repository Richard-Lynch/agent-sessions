"""`foreground.run` on a real terminal: Ctrl+C and Ctrl+Z reach only the client (issue #62).

A helper process takes a pty as its controlling terminal (as a shell does) and runs a stand-in
client through `foreground.run`; the test types into the pty as a user would. No real claude.
"""

import os
import select
import signal
import subprocess
import sys
import time

import pytest

from agent_sessions import foreground

HELPER = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from agent_sessions import foreground
status = foreground.run([sys.executable, "-c", sys.argv[1]], None)
print("STATUS", status, os.tcgetpgrp(0) == os.getpgrp(),
      signal.getsignal(signal.SIGINT) is signal.default_int_handler, flush=True)
"""
WAITS = """
import signal, time
signal.signal(signal.SIGINT, signal.SIG_DFL)
print("ready", flush=True)
time.sleep(30)
"""


def _read_until(fd: int, marker: bytes, timeout: float = 15.0) -> bytes:
    seen = b""
    deadline = time.monotonic() + timeout
    while marker not in seen and time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if ready:
            try:
                data = os.read(fd, 4096)
            except OSError:  # EIO: the helper closed its side
                break
            if not data:
                break
            seen += data
    return seen


def _run_in_terminal(client: str, keys: bytes = b"") -> tuple[int, bool, bool]:
    """The client's status as `foreground.run` saw it, whether ccs got the terminal back, and
    whether its own Ctrl+C handler was restored; `keys` are typed once the client is ready.
    """
    master, slave = os.openpty()
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, client],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        if keys:
            assert b"ready" in _read_until(master, b"ready")
            os.write(master, keys)
        output = _read_until(master, b"\0")  # never written: read to the helper's end
        assert helper.wait(timeout=15) == 0, output
    finally:
        os.close(master)
    words = output[output.index(b"STATUS") :].split()
    return int(words[1]), words[2] == b"True", words[3] == b"True"


def test_a_plain_exit_is_its_status_and_ccs_gets_the_terminal_back() -> None:
    assert _run_in_terminal("raise SystemExit(3)") == (3, True, True)


def test_ctrl_c_kills_only_the_client() -> None:
    status, back, handler = _run_in_terminal(WAITS, keys=b"\x03")
    assert status == -signal.SIGINT
    assert foreground.left_by_ctrl_c(status)
    assert back
    assert handler  # and the helper (ccs) lived to report it


def test_a_suspended_client_is_ended_and_ccs_is_never_stopped() -> None:
    status, back, handler = _run_in_terminal(WAITS, keys=b"\x1a")
    assert status == foreground.SUSPENDED
    assert back
    assert handler


def test_a_client_that_stops_itself_is_ended_too() -> None:
    stops = "import os, signal; os.kill(os.getpid(), signal.SIGTSTP)"
    assert _run_in_terminal(stops)[0] == foreground.SUSPENDED


@pytest.mark.parametrize(
    ("status", "by_ctrl_c"),
    [(-signal.SIGINT, True), (130, True), (0, False), (1, False), (-signal.SIGTERM, False)],
)
def test_left_by_ctrl_c(status: int, by_ctrl_c: bool) -> None:
    assert foreground.left_by_ctrl_c(status) is by_ctrl_c


def test_without_a_terminal_it_runs_as_a_plain_child() -> None:
    before = signal.getsignal(signal.SIGINT)
    assert foreground.run([sys.executable, "-c", "raise SystemExit(4)"], None) == 4
    assert signal.getsignal(signal.SIGINT) == before
    foreground.discard_typed_input(grace=0)  # no terminal: nothing to flush, and no error


# In this process (the pty tests above run ccs's side in a helper, out of coverage's sight): the
# terminal calls fail harmlessly on a descriptor that is no terminal, the waiting is real.

STOPS = "import os, signal; os.kill(os.getpid(), signal.SIGSTOP)"


def _start(code: str) -> int:
    """A child in a process group of its own, as `run` starts one (no Popen: the test reaps it)."""
    return os.posix_spawn(sys.executable, [sys.executable, "-c", code], {}, setpgroup=0)


def test_a_job_of_its_own_returns_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = os.pipe()  # a descriptor that is no terminal
    monkeypatch.setattr(foreground, "_foreground_tty", lambda: read)
    before = signal.getsignal(signal.SIGINT)
    try:
        assert foreground.run([sys.executable, "-c", "raise SystemExit(5)"], {}) == 5
    finally:
        os.close(read)
        os.close(write)
    assert signal.getsignal(signal.SIGINT) == before
    assert signal.getsignal(signal.SIGTTOU) == signal.SIG_DFL


def test_a_stopped_job_is_ended_as_suspended() -> None:
    pid = _start(STOPS)
    assert foreground._wait_foreground(pid, -1) == foreground.SUSPENDED
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)  # reaped


def test_a_job_that_touched_the_terminal_too_early_is_continued() -> None:
    code = "import os, signal; os.kill(os.getpid(), signal.SIGTTOU); raise SystemExit(6)"
    assert foreground._wait_foreground(_start(code), -1) == 6


def test_a_suspended_client_that_ignores_sigterm_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(foreground, "END_WAIT", 0.2)
    code = (
        "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "os.kill(os.getpid(), signal.SIGSTOP); time.sleep(30)"
    )
    pid = _start(code)
    _, status = os.waitpid(pid, os.WUNTRACED)
    assert os.WIFSTOPPED(status)
    assert foreground._end(pid) == -signal.SIGKILL


def test_a_suspended_client_that_honours_sigterm_ends_by_it() -> None:
    pid = _start(STOPS + "; import time; time.sleep(30)")
    _, status = os.waitpid(pid, os.WUNTRACED)
    assert os.WIFSTOPPED(status)
    assert foreground._end(pid) == -signal.SIGTERM


def test_queued_keys_are_dropped_from_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = os.openpty()
    try:
        assert foreground._foreground_tty() is None  # pytest's stdin is no terminal of ours
        os.write(master, b"\x03\x03")
        monkeypatch.setattr(foreground, "_foreground_tty", lambda: slave)
        foreground.discard_typed_input(grace=0)
        os.set_blocking(slave, False)
        with pytest.raises(BlockingIOError):
            os.read(slave, 16)
    finally:
        os.close(master)
        os.close(slave)
