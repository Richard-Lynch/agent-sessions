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
    started: float  # when the process started (`procStart`), as seconds since the epoch


def _process_start(value: object) -> float | None:
    """`procStart` (the process's own start, as `ps` prints it in local time), or None.

    `startedAt` is not used: a resumed job keeps the one of its first start.
    """
    if not isinstance(value, str):
        return None
    try:
        return time.mktime(time.strptime(value, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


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
    started = _process_start(data.get("procStart"))
    if started is None:
        return None
    if "bridgeSessionId" not in data:
        return Recorded("absent", started)
    bridge = data["bridgeSessionId"]
    if bridge is None or (isinstance(bridge, str) and _BRIDGE_ID.fullmatch(bridge)):
        return Recorded("off" if bridge is None else "link", started)
    return None
