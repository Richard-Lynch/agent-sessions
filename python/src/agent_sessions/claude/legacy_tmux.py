"""Legacy tmux servers, read-only: which panes exist, so a Claude in one can be placed and adopted.

Every socket in `/private/tmp/tmux-<uid>/` (`/tmp/tmux-<uid>/` elsewhere) is a server. Each is
asked once, with a 2 s timeout; one that does not answer is `cannot read`, its own state, never
"no panes" (spec §6, F10). Nothing here writes to a server.
"""

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TMUX_TIMEOUT = 2.0
PANE_FORMAT = "#{pane_pid}\t#{session_name}\t#{window_index}.#{pane_index}\t#{pane_current_path}"
OK = "ok"
NOT_PRESENT = "not present"


@dataclass(frozen=True)
class Pane:
    server: str
    pid: int
    session: str
    window: str
    cwd: str


@dataclass(frozen=True)
class ServerRead:
    """One server's answer: `ok` with its panes, `not present` (a dead socket), or `cannot read`."""

    server: str
    socket: Path
    status: str
    panes: tuple[Pane, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return self.status == OK


def socket_dir(uid: int | None = None) -> Path:
    """Where tmux keeps this user's sockets: `$TMUX_TMPDIR/tmux-<uid>`, as tmux resolves it."""
    uid = os.getuid() if uid is None else uid
    tmpdir = os.environ.get("TMUX_TMPDIR")  # ruff: ignore[banned-api] tmux's own variable, not app config
    if tmpdir:
        return Path(tmpdir) / f"tmux-{uid}"
    private = Path("/private/tmp")
    return (private if private.is_dir() else Path("/tmp")) / f"tmux-{uid}"  # ruff: ignore[hardcoded-temp-file] tmux's own fixed location


def parse_panes(server: str, text: str) -> tuple[Pane, ...]:
    panes: list[Pane] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == PANE_FORMAT.count("\t") + 1 and parts[0].isdigit():
            panes.append(Pane(server, int(parts[0]), parts[1], parts[2], parts[3]))
    return tuple(panes)


def read_server(socket: Path, tmux: str | None) -> ServerRead:
    """Ask one server for its panes."""
    server = socket.name
    if tmux is None:
        return ServerRead(server, socket, "cannot read: no `tmux` on PATH")
    try:
        done = subprocess.run(
            [tmux, "-S", str(socket), "list-panes", "-a", "-F", PANE_FORMAT],
            capture_output=True,
            text=True,
            timeout=TMUX_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ServerRead(
            server, socket, f"cannot read: server did not answer in {TMUX_TIMEOUT:g} s"
        )
    except OSError as error:
        return ServerRead(server, socket, f"cannot read: {error}")
    if done.returncode != 0:
        detail = done.stderr.strip() or done.stdout.strip()
        if "no server running" in detail or "No such file" in detail:
            return ServerRead(server, socket, NOT_PRESENT)
        return ServerRead(server, socket, f"cannot read: tmux exited {done.returncode}: {detail}")
    return ServerRead(server, socket, OK, parse_panes(server, done.stdout))


def read_servers(
    directory: Path | None = None, skip: frozenset[str] = frozenset()
) -> list[ServerRead]:
    """Every server in the socket directory but `skip` (cc's own; none without the directory)."""
    directory = socket_dir() if directory is None else directory
    if not directory.is_dir():
        return []
    tmux = shutil.which("tmux")
    reads: list[ServerRead] = []
    for entry in sorted(directory.iterdir()):
        try:
            mode = entry.stat().st_mode
        except OSError:
            continue
        if stat.S_ISSOCK(mode) and entry.name not in skip:
            reads.append(read_server(entry, tmux))
    return reads


def pane_pids(reads: list[ServerRead]) -> dict[int, str]:
    """Pane pid → server name, over the servers that answered."""
    return {pane.pid: read.server for read in reads if read.ok for pane in read.panes}
