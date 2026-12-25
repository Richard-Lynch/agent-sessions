"""A note that ccs is typing into a session someone has open, for that session's status line.

`<state dir>/claims/<conversation id>` holds two lines: when the claim expires (Unix seconds) and
what to show. A status line command reads it with the `session_id` claude gives it on stdin, so
the person at the terminal sees why their box changes and can stop typing. It is a notice, never a
lock: nothing waits on it, and a claim left behind by a crash simply expires.
https://github.com/code-is-magic/agent-sessions/issues/179
"""

import contextlib
import time
from collections.abc import Generator
from pathlib import Path

from agent_sessions.claude.state import UUID
from agent_sessions.config import Paths

LIFETIME = 90  # seconds: longer than any send, short enough for a crash's leftover to go away
NOTICE = "UNDER AGENT CONTROL"


def path(paths: Paths, session_id: str) -> Path:
    return paths.state_dir / "claims" / session_id


@contextlib.contextmanager
def claimed(paths: Paths, session_id: str) -> Generator[None]:
    """Show the notice while the block runs. A claim that cannot be written stops nothing."""
    if not UUID.match(session_id):  # it names a file
        yield
        return
    note = path(paths, session_id)
    with contextlib.suppress(OSError):
        note.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in note.parent.iterdir():  # a killed ccs left it
            with contextlib.suppress(OSError):  # another send may remove its own meanwhile
                if old.stat().st_mtime < time.time() - LIFETIME:
                    old.unlink()
        fresh = note.with_suffix(".tmp")
        fresh.write_text(f"{int(time.time()) + LIFETIME}\n{NOTICE}\n", encoding="utf-8")
        fresh.replace(note)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            note.unlink(missing_ok=True)
