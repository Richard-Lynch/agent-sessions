"""What a running claude says about itself, read-only: `<account dir>/sessions/<pid>.json`.

Every claude process keeps one, on either backend, and removes it as it exits. `bridgeSessionId` is
its own Remote Control session: absent until that is connected, null once it is turned off. The
same field in a background job's `state.json` outlives the process, so it can be an old one; and a
link on the screen can be any session's the conversation mentions.
"""

import json
import re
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
