"""What a running claude says about itself, read-only: `<account dir>/sessions/<pid>.json`.

Every claude process keeps one, on either backend, and removes it as it exits. `bridgeSessionId` is
its own Remote Control session: absent until that is connected, null once it is turned off. The
same field in a background job's `state.json` outlives the process, so it can be an old one; and a
link on the screen can be any session's the conversation mentions.
"""

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

# The process file says `session_X`; `cse_X`, as a job's state has it, is the same session.
_BRIDGE_ID = re.compile(r"(?:session|cse)_(?P<token>\w+)")


def read_process(folder: Path, pid: int) -> dict[str, object]:
    """The process's own record under the account directory `folder`; {} when there is none."""
    try:
        data = json.loads((folder / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def phone_link(folder: Path, pid: int, session_id: str) -> str | None:
    """The process's Remote Control link, or None: no link is better than another session's.

    `session_id` must be the one it runs: a process that died leaves its file, and its pid can be
    given to another.
    """
    data = read_process(folder, pid)
    bridge = data.get("bridgeSessionId")
    if data.get("sessionId") != session_id or not isinstance(bridge, str):
        return None
    match = _BRIDGE_ID.fullmatch(bridge)
    return f"https://claude.ai/code/session_{match['token']}" if match else None


@dataclass(frozen=True)
class Recorded:
    """What a process file says about Remote Control, and when that process started."""

    bridge: str  # "link" | "off" (the field is null) | "absent" (the field is missing)
    started: float  # the later of the two start times in the file, seconds since the epoch


def _process_start(value: object) -> float | None:
    """`procStart` (the process's own start, as `ps` prints it in local time), or None.

    `startedAt` of the job is not used: a resumed job keeps the one of its first start. The text
    carries no zone, so it is read in the zone of the moment, which a change of zone or clock
    moves: `recorded` pairs it with the file's own `startedAt`, which does not move.
    """
    if not isinstance(value, str):
        return None
    try:
        return time.mktime(time.strptime(value, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def _started(data: dict[str, object]) -> float | None:
    """The later of `procStart` and the file's own `startedAt` (milliseconds since the epoch).

    A caller counts the process old enough only if that is older than its grace, so a process with
    either missing, or either in the future, is never old enough. A clock corrected within the
    grace of a start can still pass for old: accepted.
    """
    local = _process_start(data.get("procStart"))
    millis = data.get("startedAt")
    if local is None or isinstance(millis, bool) or not isinstance(millis, int):
        return None
    return max(local, millis / 1000)


def recorded(folder: Path, pid: int, session_id: str) -> Recorded | None:
    """What the running process says about Remote Control, or None when it cannot be judged.

    Not judged: no file or an unreadable one, another session's (a reused pid), no start time, or
    a link that is not one.
    """
    try:
        data = json.loads((folder / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sessionId") != session_id:
        return None
    started = _started(data)
    if started is None:
        return None
    if "bridgeSessionId" not in data:
        return Recorded("absent", started)
    bridge = data["bridgeSessionId"]
    if bridge is None or (isinstance(bridge, str) and _BRIDGE_ID.fullmatch(bridge)):
        return Recorded("off" if bridge is None else "link", started)
    return None


@dataclass(frozen=True)
class Wake:
    """Cheap signs that claude's session list may have changed, for a wait to ask it only then.

    Two stats, no process spawned: the account's `sessions/` folder (a process file appears or goes
    as a claude starts or exits) and the job's own `state.json` (claude rewrites it as the job
    changes). They say only that a listing is worth making now, never what it will show: a start is
    still decided from the listing alone. A path that is not there yet is a state of its own (it
    appearing is a change); a stat that fails for any other reason counts as a change every time,
    so a folder that cannot be read never makes a wait slower.
    """

    folder: Path  # the account's claude directory
    job_id: str = ""  # the short id `--bg` printed ("": the job file is not looked at)

    def signature(self) -> tuple[int, ...]:
        """What the two paths looked like just now; equal to an earlier one if nothing moved."""
        paths = [self.folder / "sessions"]
        if self.job_id and "/" not in self.job_id and not self.job_id.startswith("."):
            paths.append(self.folder / "jobs" / self.job_id / "state.json")
        marks: list[int] = []
        for path in paths:
            try:
                found = path.stat()
            except FileNotFoundError:
                marks.extend((-1, -1))  # not there yet: it appearing is itself a change
            except OSError:
                marks.extend((-2, time.monotonic_ns()))  # cannot tell: never equal to the last
            else:
                marks.extend((found.st_mtime_ns, found.st_size))
        return tuple(marks)
