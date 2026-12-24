"""Keys typed into a real `tmux attach-session` client of a throwaway server (issue 210).

Standard library only, so every scenario also runs outside pytest (the Mac, which has tmux; the CI
devcontainer has none). The server lives on its own socket in its own folder (`-S`, `-f /dev/null`),
never the owner's. The session's pane runs a stand-in for Claude that logs every byte it reads,
quits on a second Ctrl+C with an empty prompt (Claude's rule) and can be told to stop reading (a
reply running). A client is `tmux attach-session` on a pty; its exit status is what ccs reads.
"""

import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.claude import tmux
from agent_sessions.claude.process import clean_env

TMUX = shutil.which("tmux") or "tmux"
STAND_IN = r"""
import os, select, sys, time, tty
tty.setraw(0)
if "ask" in sys.argv:  # an app that asks for extended keys, as Claude does
    os.write(1, b"\x1b[>4;2m")
os.write(1, b"READY\r\n")
log = open(sys.argv[1], "ab", buffering=0)
box, armed = b"", 0.0
while True:
    if "busy" in sys.argv and os.path.exists(sys.argv[1] + ".busy"):  # a reply is running
        ready, _, _ = select.select([0], [], [], 0.05)
        if not ready:
            continue
        data = os.read(0, 4096)
        log.write(data.hex().encode() + b"\n")
        if b"\x03" in data:  # Claude: Ctrl+C interrupts the reply (and is not a quit)
            os.unlink(sys.argv[1] + ".busy")
            open(sys.argv[1] + ".interrupted", "w").close()  # the reply was interrupted
            armed = 0.0
        continue
    data = os.read(0, 4096)
    if not data:
        break
    log.write(data.hex().encode() + b"\n")
    for byte in data:
        if byte == 3:
            now = time.monotonic()
            if box:
                box = b""
            elif now - armed < 2.0:
                sys.exit(0)
            else:
                armed = now
        else:
            box += bytes([byte])
"""
CTRL_Z = b"\x1a"
CTRL_C = b"\x03"
PREFIX_D = b"\x02d"  # tmux's default prefix, on a server without the owner's tmux.conf
SHIFT_CTRL_Z = b"\x1b[27;6;122~"  # what iTerm reports with modifyOtherKeys
SHIFT_CTRL_Z_KITTY = b"\x1b[122;6u"
CTRL_BACKSLASH = b"\x1c"
SHIFT_CTRL_C = b"\x1b[27;6;99~"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Server:
    """One throwaway tmux server with one session (`t`); `close` kills only this socket's server."""

    def __init__(
        self,
        *,
        ccs_pane: bool = True,
        ask: bool = False,
        shell: str | None = None,
        before: tuple[tuple[str, ...], ...] = (),
        env: dict[str, str] | None = None,
    ) -> None:
        self.pid = 0
        self.folder = Path(tempfile.mkdtemp(prefix="qol210"))
        self.socket = self.folder / "s"
        self.log = self.folder / "seen"
        self.env = {k: v for k, v in clean_env().items() if k not in ("TMUX", "TMUX_PANE")}
        self.env["TERM"] = "xterm-256color"
        self.env.update(env or {})
        script = self.folder / "standin.py"
        script.write_text(STAND_IN, encoding="utf-8")
        flags = ["ask"] * ask + ["busy"]
        self.tmux(
            *("new-session", "-d", "-s", "t", "-x", "80", "-y", "24"),
            *(sys.executable, str(script), str(self.log), *flags),
        )
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        self.pid = int(pid) if pid.isdigit() else 0  # this server's own, for `close`
        self.tmux("set-option", "-s", "extended-keys", "always")
        if ccs_pane:
            self.tmux("set-option", "-p", "-t", "t:", tmux.UUID_OPTION, "x")
        if shell:
            self.tmux("set-option", "-g", "default-shell", shell)
        for command in before:  # the owner's own configuration
            self.tmux(*command)
        self.tmux(*tmux.CTRL_Z_BINDING)
        self.set_leave_bindings()

    def set_leave_bindings(self) -> None:
        """What `tmux.Server.set_leave_bindings` does, through this server's own socket."""
        free = []
        for key in tmux.LEAVE_KEYS:
            read = self.tmux("list-keys", "-T", "root", key)
            if read.returncode and tmux.is_unbound(read.stderr, key):
                free.append(key)
        if free:
            self.tmux(*tmux.leave_bindings(tuple(free)))

    def tmux(self, *args: str, timeout: float = 10) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [TMUX, "-S", str(self.socket), "-f", "/dev/null", *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    def alive(self) -> bool:
        return self.tmux("has-session", "-t", "=t").returncode == 0

    def seen(self) -> list[str]:
        """The hex of each read the pane's program made."""
        return self.log.read_text().split() if self.log.exists() else []

    def reply_running(self, running: bool) -> None:
        busy = Path(f"{self.log}.busy")
        if running:
            busy.write_text("1")
        else:
            busy.unlink(missing_ok=True)

    def close(self) -> None:
        """Stop this server, and only this one: by its pid when `kill-server` does not return."""
        try:
            self.tmux("kill-server", timeout=3)
        except subprocess.TimeoutExpired:
            self.stop_by_pid()
        for _ in range(20):  # a server leaves a moment after kill-server
            if not (self.pid and _alive(self.pid)):
                break
            time.sleep(0.1)
        else:  # it did not go: the pid is this server's own
            self.stop_by_pid()
        shutil.rmtree(self.folder, ignore_errors=True)

    def stop_by_pid(self) -> None:
        if self.pid:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
            for _ in range(50):
                if not _alive(self.pid):
                    return
                time.sleep(0.1)
            msg = f"the tmux server {self.pid} of {self.socket} is still running"
            raise RuntimeError(msg)


class Client:
    """A `tmux attach-session` on a pty, as ccs runs it; `status` is how it ended."""

    def __init__(
        self,
        server: Server,
        *,
        view: bool = True,
        session: str = "t",
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.master, slave = os.openpty()
        env = {**server.env, **({tmux.LEAVE_VIEW_ENV: "1"} if view else {}), **(extra_env or {})}
        self.process = subprocess.Popen(
            [TMUX, "-S", str(server.socket), "attach-session", "-t", f"={session}"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
        )
        os.close(slave)
        self.drain(1.0)

    def drain(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if ready:
                try:
                    os.read(self.master, 65536)
                except OSError:
                    return

    def type(self, *keys: bytes) -> None:
        for key in keys:
            with contextlib.suppress(OSError):
                os.write(self.master, key)
            self.drain(0.25)

    def status(self, wait: float = 2.0) -> int | None:
        """Its exit status (`-N`: killed by signal N), or None when it is still attached."""
        end = time.monotonic() + wait
        while time.monotonic() < end:
            self.drain(0.05)
            code = self.process.poll()
            if code is not None:
                return code
        return None

    def close(self) -> None:
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
        with contextlib.suppress(OSError):
            os.close(self.master)


@dataclass(frozen=True)
class Outcome:
    status: int | None  # None: the client was still attached
    alive: bool  # the session still exists
    seen: list[str]  # the pane's reads
    interrupted: bool = False  # a running reply was interrupted (the stand-in says so)


def press(
    *keys: bytes, view: bool = True, ccs_pane: bool = True, ask: bool = False, busy: bool = False
) -> Outcome:
    """One client types `keys` into a fresh server; how it ended."""
    server = Server(ccs_pane=ccs_pane, ask=ask)
    client = Client(server, view=view)
    try:
        if busy:
            server.reply_running(True)
        client.type(*keys)
        status = client.status()
        interrupted = Path(f"{server.log}.interrupted").exists()
        return Outcome(status, server.alive(), server.seen(), interrupted)
    finally:
        client.close()
        server.close()


VIEW = tmux.LEAVE_VIEW_STATUS
SCENARIOS: dict[str, tuple[Callable[[], Outcome], int | None, bool]] = {
    # name: (what to run, the client's expected status, the session expected to exist)
    "Ctrl+Z": (lambda: press(CTRL_Z), 0, True),
    "prefix+d": (lambda: press(PREFIX_D), 0, True),
    "Shift+Ctrl+Z (xterm)": (lambda: press(SHIFT_CTRL_Z), VIEW, True),
    "Shift+Ctrl+Z (kitty)": (lambda: press(SHIFT_CTRL_Z_KITTY), VIEW, True),
    "Ctrl+Backslash": (lambda: press(CTRL_BACKSLASH), VIEW, True),
    "Shift+Ctrl+Z, view off": (lambda: press(SHIFT_CTRL_Z, view=False), 0, True),
    "Ctrl+Backslash, view off": (lambda: press(CTRL_BACKSLASH, view=False), 0, True),
    "text typed, then Shift+Ctrl+Z": (lambda: press(b"hi", SHIFT_CTRL_Z), VIEW, True),
    "reply running, Shift+Ctrl+Z": (lambda: press(SHIFT_CTRL_Z, busy=True), VIEW, True),
    "reply running, Ctrl+Z": (lambda: press(CTRL_Z, busy=True), 0, True),
    "Ctrl+C twice, empty prompt": (lambda: press(CTRL_C, CTRL_C), 0, False),
    "text typed, Ctrl+C twice": (lambda: press(b"hi", CTRL_C, CTRL_C), None, True),
    "Ctrl+C once": (lambda: press(CTRL_C), None, True),
    "reply running, Ctrl+C twice": (lambda: press(CTRL_C, CTRL_C, busy=True), None, True),
    "Shift+Ctrl+C (not bound: it reaches the pane)": (
        lambda: press(SHIFT_CTRL_C, ask=True),
        None,
        True,
    ),
}


def two_clients_on_one_session() -> tuple[int | None, int | None, bool, int | None]:
    """A presses Shift+Ctrl+Z, B stays; then B presses Ctrl+Z: (A, B before, B alive, B after)."""
    server = Server()
    first, second = Client(server), Client(server)
    try:
        first.type(SHIFT_CTRL_Z)
        a = first.status()
        b_before = second.status(0.5)
        second.type(CTRL_Z)
        return a, b_before, server.alive(), second.status()
    finally:
        first.close()
        second.close()
        server.close()


def an_old_leave_does_not_mark_the_next_client() -> tuple[int | None, int | None]:
    """One client leaves by Shift+Ctrl+Z; the next one on the session leaves by Ctrl+Z."""
    server = Server()
    try:
        first = Client(server)
        first.type(SHIFT_CTRL_Z)
        a = first.status()
        first.close()
        second = Client(server)
        second.type(CTRL_Z)
        b = second.status()
        second.close()
        return a, b
    finally:
        server.close()


def a_client_that_dies_right_after_the_key() -> tuple[int | None, int | None]:
    """Shift+Ctrl+Z then SIGKILL at once (VIEW or -9, nothing else); then a later client."""
    server = Server()
    try:
        first = Client(server)
        first.type(SHIFT_CTRL_Z)
        with contextlib.suppress(OSError):  # it may have left already
            os.killpg(first.process.pid, signal.SIGKILL)
        a = first.status()
        first.close()
        second = Client(server)
        second.type(CTRL_Z)
        b = second.status()
        second.close()
        return a, b
    finally:
        server.close()


def a_lost_connection_is_not_the_key() -> int | None:
    """The terminal vanishes (the pty's master closes) with the session running."""
    server = Server()
    client = Client(server)
    try:
        os.close(client.master)
        client.master = os.open(os.devnull, os.O_RDONLY)
        return client.status(3.0)
    finally:
        client.close()
        server.close()


def keys_pass_unchanged_in_a_pane_that_is_not_ccs() -> dict[str, tuple[list[str], list[str]]]:
    """Per key and way of asking for keys: (the pane's reads with the bindings, without them)."""
    found: dict[str, tuple[list[str], list[str]]] = {}
    for name, key in (("Shift+Ctrl+Z", SHIFT_CTRL_Z), ("Ctrl+Backslash", CTRL_BACKSLASH)):
        for ask in (False, True):
            bound = press(key, ccs_pane=False, ask=ask)
            server = Server(ccs_pane=False, ask=ask)
            for key_name in tmux.LEAVE_KEYS:  # the same server, without the leave bindings
                server.tmux("unbind-key", "-n", key_name)
            client = Client(server)
            try:
                client.type(key)
                unbound = server.seen()
            finally:
                client.close()
                server.close()
            found[f"{name} ask={ask}"] = (bound.seen, unbound)
    return found


def two_clients(first_view: bool, key: bytes) -> tuple[int | None, int | None]:
    """Two clients on one server, one with the view and one without, attached in either order.

    Each presses `key` in turn: (the first one's status, the second one's).
    """
    server = Server()
    first = Client(server, view=first_view)
    second = Client(server, view=not first_view)
    try:
        first.type(key)
        a = first.status()
        second.type(key)
        return a, second.status()
    finally:
        first.close()
        second.close()
        server.close()


def a_shell(
    shell: str, key: bytes, *, view: bool, env: dict[str, str] | None = None
) -> tuple[int | None, bool]:
    """One client on a server whose `default-shell` is `shell`: (its status, the session alive)."""
    server = Server(shell=shell)
    client = Client(server, view=view, extra_env=env)
    try:
        client.type(key)
        return client.status(), server.alive()
    finally:
        client.close()
        server.close()


def the_variable_stays_in_the_client() -> dict[str, bool]:
    """Whether `LEAVE_VIEW_ENV` shows up anywhere but the client, after a client with the view
    attached and made a window. Only booleans: the environments hold the host's secrets."""
    server = Server()
    client = Client(server)
    name = tmux.LEAVE_VIEW_ENV
    try:
        out = server.folder / "pane-env"
        server.tmux(
            *("new-window", "-t", "t:", "-d", "-n", "w2"),
            f'echo "x${{{name}}}x" > {out}; sleep 5',
        )
        for _ in range(40):
            if out.exists() and out.read_text().strip():
                break
            time.sleep(0.1)
        return {
            "global environment": name in server.tmux("show-environment", "-g").stdout,
            "session environment": name in server.tmux("show-environment", "-t", "t").stdout,
            "update-environment": name
            in server.tmux("show-options", "-g", "update-environment").stdout,
            "a new window's program": out.read_text().strip() != "xx",
        }
    finally:
        client.close()
        server.close()


OWNERS = {
    "mentions @agents_uuid": (
        (),
        ("if-shell", "-F", "#{@agents_uuid}", "next-window", "next-window"),
    ),
    "repeat flag -r": (("-r",), ("next-window",)),
    "note -N with words of a listing": (("-N", "a note -T root x"), ("next-window",)),
    "quoted conditional": ((), ("if-shell", "-F", "1", "next-window")),
    "plain": ((), ("next-window",)),
}


def the_owners_binding(key: str, ccs_pane: bool, owner: str) -> tuple[bool, str, int | None]:
    """The owner bound `key` first: (ccs left it alone, the window after the key, status)."""
    flags, command = OWNERS[owner]
    server = Server(
        ccs_pane=ccs_pane,
        before=(
            ("new-window", "-d", "-t", "t:", "sleep 60"),
            ("bind-key", "-n", *flags, key, *command),
        ),
    )
    client = Client(server)
    try:
        client.type(CTRL_BACKSLASH if key == "C-\\" else SHIFT_CTRL_Z)
        listing = server.tmux("list-keys", "-T", "root", key).stdout
        window = server.tmux("display-message", "-p", "-t", "t", "#{window_index}").stdout.strip()
        return tmux.LEAVE_VIEW_ENV not in listing, window, client.status(0.5)
    finally:
        client.close()
        server.close()
