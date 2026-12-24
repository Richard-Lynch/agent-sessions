"""Keys typed into `attach_proxy.run` in front of a real tmux client (issue 210).

Standard library only, so the scenarios also run outside pytest (a host without the dev
dependencies). A throwaway tmux server on its own socket (`-S <short path>`, `-f /dev/null`) holds
one session whose pane runs a stand-in for Claude; a helper process takes a pty as its controlling
terminal and calls `attach_proxy.run` on `tmux attach-session`; the scenario types into that pty
as a user would. Nothing here touches a real tmux server or session.

The stand-in follows Claude's rule for Ctrl+C: a typed prompt is cleared by the first press, an
empty one is armed by the first and the second (within two seconds) quits. It logs what it reads.
"""

import contextlib
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from agent_sessions.claude import tmux
from agent_sessions.claude.process import clean_env

STAND_IN = r"""
import os, sys, time, tty
tty.setraw(0)
log = open(sys.argv[1], "ab", buffering=0)
os.write(1, b"READY\r\n")
box, armed = b"", 0.0
while True:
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
HELPER = """
import fcntl, os, sys, termios, types
shim = types.ModuleType("agent_sessions")  # the package without its metadata (no install needed)
shim.__path__ = [os.environ["AGENT_SESSIONS_SRC"]]
sys.modules["agent_sessions"] = shim
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from agent_sessions import attach_proxy
result = attach_proxy.run(sys.argv[1:], None)
print("OUTCOME", result.status, result.leave.name, flush=True)
"""
ENV_DROP = ("TMUX", "TMUX_PANE")
TMUX = shutil.which("tmux") or "tmux"


@dataclass(frozen=True)
class Result:
    status: int
    leave: str
    alive: bool  # the tmux session still exists
    seen: bytes  # what the stand-in read, hex words joined by spaces


class Server:
    """One throwaway tmux server and its session; `close` kills only this socket's server."""

    def __init__(self, extended_keys: str = "always") -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="qol210"))
        self.log = self.folder / "seen"
        self.socket = self.folder / "s"
        self.env = {k: v for k, v in clean_env().items() if k not in ENV_DROP}
        self.env["TERM"] = "xterm-256color"
        script = self.folder / "standin.py"
        script.write_text(STAND_IN, encoding="utf-8")
        self.tmux(
            "new-session",
            "-d",
            "-s",
            "t",
            "-x",
            "80",
            "-y",
            "24",
            sys.executable,
            str(script),
            str(self.log),
        )
        self.tmux("set-option", "-s", "extended-keys", extended_keys)
        self.tmux("set-option", "-p", "-t", "t:", tmux.UUID_OPTION, "x")
        self.tmux(*tmux.CTRL_Z_BINDING)

    def tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [TMUX, "-S", str(self.socket), "-f", "/dev/null", *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def alive(self) -> bool:
        return self.tmux("has-session", "-t", "=t").returncode == 0

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.tmux("kill-server")
        shutil.rmtree(self.folder, ignore_errors=True)


def _read(master: int, until: bytes, timeout: float = 15.0) -> bytes:
    seen = b""
    end = time.monotonic() + timeout
    while until not in seen and time.monotonic() < end:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                data = os.read(master, 65536)
            except OSError:
                break
            if not data:
                break
            seen += data
    return seen


def scenario(
    keys: list[bytes | float], *, server: Server, other: str | None = None, wait: float = 15.0
) -> Result:
    """Type `keys` (bytes, or a float: seconds to wait) once the pane is drawn; the outcome.

    `other` is a tmux command run on the server after the keys (a kill from "another client").
    """
    master, slave = os.openpty()
    src = str(Path(tmux.__file__).parent.parent)
    env = {**server.env, "AGENT_SESSIONS_SRC": src}
    helper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            HELPER,
            TMUX,
            "-S",
            str(server.socket),
            "attach-session",
            "-t",
            "=t",
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        env=env,
    )
    os.close(slave)
    try:
        output = _read(master, b"READY")
        for key in keys:
            if isinstance(key, float):
                time.sleep(key)
            else:
                os.write(master, key)
                time.sleep(0.15)
        if other:
            server.tmux(*other.split())
        output += _read(master, b"OUTCOME", wait)
        helper.wait(timeout=wait)
    finally:
        os.close(master)
        if helper.poll() is None:
            helper.kill()
    words = output.split(b"OUTCOME ")[-1].split()
    logged = server.log.read_bytes() if server.log.exists() else b""
    seen = b" ".join(logged.split())
    return Result(int(words[0]), words[1].decode(), server.alive(), seen)
