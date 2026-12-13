"""Remote Control evidence: the bridge lines in a session's `--debug-file`, and the phone link.

The regexes are the launcher watchdog's, which has parsed this format since 2026-10. A
generation starts when the session's process starts; lines older than that belong to a previous
process writing the same file and are ignored (spec §5).
"""

import contextlib
import fcntl
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions.errors import SourceUnreadableError

HEARTBEAT_STALE = 180.0  # seconds; the bridge beats every ~20-60 s (measured by the watchdog)

_TS = r"(?P<ts>\d{4}-\d\d-\d\dT[\d:.]+Z)"
_STATE_RE = re.compile(_TS + r" .*\[bridge:repl\] handleStateChange state=(?P<state>\w+)")
_TEARDOWN_RE = re.compile(_TS + r" .*(\[remote-bridge\] Torn down|\[bridge:repl\] Hook cleanup)")
_HEARTBEAT_RE = re.compile(_TS + r" .*CCRClient: Heartbeat sent")
PHONE_LINK_RE = re.compile(r"https://claude\.ai/code/session_\w+")

TORN_DOWN = "torn_down"
CONNECTED = "connected"


@dataclass(frozen=True)
class Bridge:
    """What the debug file says about the Remote Control bridge, for one generation."""

    state: str | None  # last `handleStateChange state=…`, or TORN_DOWN
    heartbeat: float | None  # epoch seconds of the last heartbeat
    connected: bool  # a `state=connected` line was seen in this generation
    lines: int  # lines read (0 distinguishes "no evidence" from "evidence of nothing")

    def rc(self, now: float) -> str:
        """The RC column: `ok`, `down` or `?` (spec §4.5)."""
        if self.state == TORN_DOWN:
            return "down"
        if self.heartbeat is None:
            return "?" if self.lines == 0 else "down"
        return "ok" if now - self.heartbeat <= HEARTBEAT_STALE else "down"


def _epoch(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC).timestamp()


def parse_bridge(text: str, since: float = 0.0) -> Bridge:
    """Read the bridge lines newer than `since` (epoch seconds)."""
    state: str | None = None
    heartbeat: float | None = None
    connected = False
    lines = 0
    for line in text.splitlines():
        match = _HEARTBEAT_RE.match(line) or _STATE_RE.match(line) or _TEARDOWN_RE.match(line)
        if match is None or _epoch(match["ts"]) < since:
            continue
        lines += 1
        if "Heartbeat sent" in line:
            heartbeat = _epoch(match["ts"])
        elif "handleStateChange" in line:
            state = match["state"]
            connected = connected or state == CONNECTED
        else:
            state = TORN_DOWN
    return Bridge(state=state, heartbeat=heartbeat, connected=connected, lines=lines)


def follow_rotation(log_dir: Path) -> list[str]:
    """Undo what Claude's 10 MB `--debug-file` rotation does to cc's layout; what was re-linked.

    cc starts a session on `pending-X.debug.log` and then makes that path a symlink to
    `<id>.debug.log`. When the file reaches its size limit, Claude renames the path it was given,
    which is the symlink, to `pending-X.debug.log.1` and starts a new regular file at
    `pending-X.debug.log`. `<id>.debug.log` then stops growing and the bridge looks gone. This puts
    the live file back at `<id>.debug.log` (the old one becomes `<id>.debug.log.1`) and the
    symlink back at the pending path, so the next rotation is handled the same way. `ccs list`
    and the supervisor both call this: a lock file serialises them, and every check is made under
    it, so a second caller finds nothing left to do.
    """
    if not any(log_dir.glob("pending-*.debug.log.*")):
        return []
    moved: list[str] = []
    try:
        lock = (log_dir / ".rotation.lock").open("a")
    except OSError:
        return []  # an unwritable log dir: leave it as it is rather than fail the caller
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for link in log_dir.glob("pending-*.debug.log.*"):
            name = _relink(log_dir, link)
            if name:
                moved.append(name)
    return moved


def _relink(log_dir: Path, link: Path) -> str | None:
    """One rotated pending path put back (under the lock); the id-keyed name, or None."""
    if not link.is_symlink():
        return None
    final = log_dir / link.readlink()
    live = link.with_name(link.name.rsplit(".", 1)[0])
    if live.is_symlink() or not live.is_file() or not final.name.endswith(".debug.log"):
        return None
    with contextlib.suppress(OSError):
        if final.exists():
            final.replace(final.with_name(f"{final.name}.1"))
        live.replace(final)
        # Swapped in whole: a file claude reopened at the pending path meanwhile is replaced too,
        # never left beside a symlink that failed to appear.
        staged = live.with_name(f".{live.name}.link")
        staged.unlink(missing_ok=True)
        staged.symlink_to(final.name)
        staged.replace(live)
        link.unlink()
        return final.name
    return None


def read_bridge(path: Path, since: float = 0.0) -> Bridge | None:
    """The bridge evidence in `path`, `None` when there is no file yet."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as error:
        msg = f"cannot read: {path}: {error}"
        raise SourceUnreadableError(msg) from error
    return parse_bridge(text, since)


def phone_link(logs_text: str) -> str | None:
    """The Remote Control link in `claude logs` output, if it has been printed."""
    match = PHONE_LINK_RE.search(logs_text)
    return match.group(0) if match else None
