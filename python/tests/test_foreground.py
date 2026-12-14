"""`foreground.run` on a real terminal: Ctrl+C and Ctrl+Z reach only the client (issue #62).

A helper process takes a pty as its controlling terminal (as a shell does) and runs a stand-in
client through `foreground.run`; the test types into the pty as a user would. No real claude. After
`run` the helper reports, then waits for a line in its restored (canonical, ISIG) terminal: a
Ctrl+C that got past `run` would kill it there.
"""

import os
import select
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable

import pytest

from agent_sessions import foreground

HELPER = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from agent_sessions import foreground
foreground.DRAIN_QUIET = 1.0  # room for a loaded test machine between the keys typed
status = foreground.run([sys.executable, "-c", sys.argv[1]], None)
print("STATUS", status, os.tcgetpgrp(0) == os.getpgrp(),
      signal.getsignal(signal.SIGINT) is signal.default_int_handler, flush=True)
print("LINE", repr(sys.stdin.readline()), flush=True)
"""
READY = """
import os, signal, time
signal.signal(signal.SIGINT, signal.SIG_DFL)
while os.tcgetpgrp(0) != os.getpgrp():  # until ccs has handed the terminal over
    time.sleep(0.01)
print("ready", flush=True)
"""
WAITS = READY + "time.sleep(30)\n"
# A clean exit 0 on a line; the Ctrl+C typed after it land in ccs's drain (or, early, are ignored).
LEAVES = READY.replace("SIG_DFL", "SIG_IGN") + "import sys; sys.stdin.readline()\n"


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


def _run_in_terminal(client: str, keys: bytes = b"", gap: float = 0.0) -> tuple[int, bool, bool]:
    """The client's status as `foreground.run` saw it, whether ccs got the terminal back, and
    whether its own Ctrl+C handler was restored; `keys` are typed once the client is ready, `gap`
    seconds apart. The helper must then read a whole line: ccs survived and got its modes back.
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
            for key in keys:
                os.write(master, bytes([key]))
                time.sleep(gap)
        output = _read_until(master, b"STATUS")
        os.write(master, b"ok\n")
        output += _read_until(master, b"\0")  # never written: read to the helper's end
        assert helper.wait(timeout=15) == 0, output
        assert b"LINE 'ok\\n'" in output, output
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


def test_a_held_ctrl_c_never_reaches_ccs() -> None:
    # Key repeat: the first Ctrl+C kills the client, the rest land on ccs, which swallows them.
    assert _run_in_terminal(WAITS, keys=b"\x03" * 15, gap=0.03) == (-signal.SIGINT, True, True)


def test_ctrl_c_after_a_clean_exit_never_reaches_ccs() -> None:
    assert _run_in_terminal(LEAVES, keys=b"\n\x03\x03\x03", gap=0.03) == (0, True, True)


def test_a_client_that_touched_the_terminal_too_early_is_handed_it() -> None:
    code = "import os, signal; os.kill(os.getpid(), signal.SIGTTOU); raise SystemExit(6)"
    assert _run_in_terminal(code)[0] == 6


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


TTOU = "import os, signal; os.kill(os.getpid(), signal.SIGTTOU); "


def test_a_job_that_touched_the_terminal_too_early_is_continued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(foreground, "_give_terminal", lambda _fd, _pgrp: True)
    assert foreground._wait_foreground(_start(TTOU + "raise SystemExit(6)"), -1) == 6


def test_a_failed_handover_counts_as_suspended() -> None:
    assert foreground._wait_foreground(_start(TTOU + "raise SystemExit(6)"), -1) == (
        foreground.SUSPENDED
    )


def test_handovers_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(foreground, "_give_terminal", lambda _fd, _pgrp: True)
    code = TTOU.rstrip("; ") + "\nfor _ in range(9): os.kill(os.getpid(), signal.SIGTTOU)"
    assert foreground._wait_foreground(_start(code), -1) == foreground.SUSPENDED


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
    assert foreground._end(pid) in (-signal.SIGTERM, -signal.SIGKILL)  # SIGKILL: a slow exit


def test_sigterm_or_sighup_to_ccs_exits_through_the_restore() -> None:
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as raised, foreground._exiting(foreground._FATAL):
        os.kill(os.getpid(), signal.SIGTERM)
    assert raised.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == before


def test_ccs_leaving_mid_run_ends_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = os.pipe()
    pids: list[int] = []

    def leaves(pid: int, _fd: int) -> int:
        pids.append(pid)
        raise SystemExit(128 + signal.SIGHUP)

    monkeypatch.setattr(foreground, "_foreground_tty", lambda: read)
    monkeypatch.setattr(foreground, "_wait_foreground", leaves)
    try:
        with pytest.raises(SystemExit):
            foreground.run([sys.executable, "-c", "import time; time.sleep(30)"], {})
    finally:
        os.close(read)
        os.close(write)
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)  # ended and reaped


@pytest.mark.parametrize("with_modes", [True, False])
def test_queued_keys_are_dropped_from_a_terminal(with_modes: bool) -> None:
    master, slave = os.openpty()
    try:
        assert foreground._foreground_tty() is None  # pytest's stdin is no terminal of ours
        os.write(master, b"abc\n")
        assert select.select([slave], [], [], 5)[0]  # a whole line: readable before the drain
        modes = termios.tcgetattr(slave)
        foreground._drain(slave, modes if with_modes else None)
        termios.tcsetattr(slave, termios.TCSANOW, modes)  # as `run` does after
        os.set_blocking(slave, False)
        with pytest.raises(BlockingIOError):
            os.read(slave, 16)
    finally:
        os.close(master)
        os.close(slave)


def test_the_drain_ends_on_a_hang_up_and_at_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = os.openpty()
    try:
        modes = termios.tcgetattr(slave)
        monkeypatch.setattr(foreground, "DRAIN_MAX", 0.0)
        foreground._drain(slave, modes)  # no time at all: straight to the flush
        monkeypatch.setattr(foreground, "DRAIN_MAX", 5.0)
        os.write(master, b"abc\n")
        os.close(master)
        master = -1
        foreground._drain(slave, modes)  # a hung-up terminal: its errors are not ccs's
    finally:
        if master >= 0:
            os.close(master)
        os.close(slave)


def test_the_terminal_modes_are_restored_after_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = os.openpty()
    try:
        before = termios.tcgetattr(slave)
        monkeypatch.setattr(foreground, "_foreground_tty", lambda: slave)
        assert foreground.run([sys.executable, "-c", "raise SystemExit(5)"], {}) == 5
        assert termios.tcgetattr(slave) == before
    finally:
        os.close(master)
        os.close(slave)


def _eio(_fd: int, _n: int) -> bytes:
    raise OSError(5, "hung up")


@pytest.mark.parametrize("read", [_eio, lambda _fd, _n: b""])
def test_the_drain_stops_at_an_end_of_input(
    monkeypatch: pytest.MonkeyPatch, read: Callable[[int, int], bytes]
) -> None:
    master, slave = os.openpty()
    try:
        modes = termios.tcgetattr(slave)
        os.write(master, b"abc\n")
        monkeypatch.setattr(foreground.os, "read", read)
        monkeypatch.setattr(foreground, "DRAIN_QUIET", 30.0)  # only the end of input stops it
        foreground._drain(slave, modes)
    finally:
        monkeypatch.undo()
        os.close(master)
        os.close(slave)
