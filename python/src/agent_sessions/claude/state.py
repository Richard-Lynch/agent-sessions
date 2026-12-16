"""Session records from `claude agents --json`, and the status normalised the way spec §6 says.

A background record carries a short `id` (8 hex), the conversation's `sessionId`, a `state`, and,
while its process lives, a `pid` and a `status`. An interactive record has no `id` and no `state`.
cc decides from `status`; `state` only says stopped/failed; a background record with no `pid` is
**dead** (its daemon went away). Anything else is `unknown`, never guessed.
"""

import json
import re
from dataclasses import dataclass
from enum import StrEnum

from agent_sessions.errors import SourceUnreadableError

SHORT_ID = re.compile(r"\A[0-9a-f]{8}\Z")
UUID = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


class State(StrEnum):
    """cc's STATE column."""

    WAITING = "waiting"
    BUSY = "busy"
    IDLE = "idle"
    SHELL = "shell"
    STARTING = "starting"
    FAILED = "failed"
    DEAD = "dead"
    STOPPED = "stopped"
    UNKNOWN = "unknown"


LIVE_STATUSES = frozenset({State.IDLE, State.BUSY, State.WAITING, State.SHELL})
# The order `cc list` shows them in (spec §4.5): what needs you first.
SORT_ORDER = {
    State.WAITING: 0,
    State.BUSY: 1,
    State.IDLE: 2,
    State.SHELL: 2,
    State.STARTING: 2,
    State.FAILED: 3,
    State.DEAD: 4,
    State.STOPPED: 5,
    State.UNKNOWN: 6,
}
# A `state` that ends a background session. `done` and `blocked` are NOT in it: a fresh idle
# session reports `state: blocked`, one that finished a turn `state: done` (spike, Appendix A).
ENDED_STATES = {"stopped": State.STOPPED, "failed": State.FAILED, "exited": State.FAILED}
# The `state` cc gives a session that has no process YET (`core.effective_state`).
STARTING_MARK = "starting"
# A row cc builds from a transcript (spec §6): a stopped interactive session cc did not start.
TRANSCRIPT_KIND = "transcript"
# A row cc builds from sessions.json (issue #13 §1): a stopped tmux session claude no longer lists.
RECORD_KIND = "record"


@dataclass(frozen=True)
class Session:
    """One row of `claude agents --json`, as cc reads it."""

    kind: str
    id: str
    session_id: str
    name: str
    cwd: str
    pid: int | None
    status: str | None
    raw_state: str | None
    started_at_ms: int | None
    account: str = ""  # the cc account whose listing it came from; "" with no [accounts]

    @property
    def background(self) -> bool:
        return self.kind == "background"

    @property
    def live(self) -> bool:
        """A process exists for it (so `attach`, `stop` and `logs` have something to reach)."""
        return self.pid is not None

    @property
    def state(self) -> State:
        return normalise(self)

    @property
    def ref(self) -> str:
        """What a user types to mean this session: the short id, else the conversation id."""
        return self.id or self.session_id


def normalise(session: Session) -> State:
    """Spec §6's table, row by row."""
    if session.kind == "background":
        if session.raw_state in ENDED_STATES:
            return ENDED_STATES[session.raw_state]
        if session.pid is None:  # `core.effective_state` marks one that is still starting
            return State.STARTING if session.raw_state == STARTING_MARK else State.DEAD
        return _from_status(session.status)
    if session.kind == "interactive":
        return _from_status(session.status)
    if session.kind in {TRANSCRIPT_KIND, RECORD_KIND}:
        return State.STOPPED
    return State.UNKNOWN


def shown_state(state: State, agents: int) -> State:
    """The STATE a listing shows (issue #65): idle with background subagents running is busy.

    Only what a listing shows: the send gate, heal and restart keep reading `Session.state`, so
    such a session still takes queued input.
    """
    return State.BUSY if state is State.IDLE and agents > 0 else state


def _from_status(status: str | None) -> State:
    if status in LIVE_STATUSES:
        return State(status)
    return State.UNKNOWN


def _text(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    return value if isinstance(value, str) else ""


def _optional_text(record: dict[str, object], key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) else None


def _optional_int(record: dict[str, object], key: str) -> int | None:
    value = record.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_agents(text: str, account: str = "") -> list[Session]:
    """`claude agents --json` output as records; unparsable input is unreadable, not empty.

    `account` tags every record with the cc account whose `claude` printed it.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        msg = f"cannot read: `claude agents --json` did not print JSON ({error})"
        raise SourceUnreadableError(msg) from error
    if not isinstance(data, list):
        msg = f"cannot read: `claude agents --json` printed a {type(data).__name__}, not a list"
        raise SourceUnreadableError(msg)
    sessions: list[Session] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            msg = f"cannot read: `claude agents --json` entry {index} is not an object"
            raise SourceUnreadableError(msg)
        sessions.append(
            Session(
                kind=_text(item, "kind"),
                id=_text(item, "id"),
                session_id=_text(item, "sessionId"),
                name=_text(item, "name"),
                cwd=_text(item, "cwd"),
                pid=_optional_int(item, "pid"),
                status=_optional_text(item, "status"),
                raw_state=_optional_text(item, "state"),
                started_at_ms=_optional_int(item, "startedAt"),
                account=account,
            )
        )
    return sessions


def sort_key(session: Session) -> tuple[int, int]:
    """Spec §4.5: waiting → busy → idle → failed → stopped, then the most recent first."""
    return (SORT_ORDER[session.state], -(session.started_at_ms or 0))
