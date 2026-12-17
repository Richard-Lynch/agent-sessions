"""A session that moved to another conversation stays the same session (agent-sessions issue 195).

`/clear` and `/resume` inside Claude Code change the conversation a running process works on. The
process, its tmux pane and its background job stay; the conversation id, which cc keys everything
by, does not. So whenever cc reads claude's listing, it looks for its own sessions that now run
another id, and moves what is kept by id: the record, the keepalive binding, the debug log's name,
and the tmux session's name and tag.
"""

import contextlib

from agent_sessions import keepalive, sessions
from agent_sessions.claude import tmux
from agent_sessions.claude.state import Session
from agent_sessions.config import Paths
from agent_sessions.errors import CcError, SourceUnreadableError

Records = dict[str, sessions.Record]


def follow(
    paths: Paths, server: tmux.Server, found: list[Session], home_account: str = ""
) -> Records | None:
    """Move what cc keeps for each session in `found` that runs another conversation now.

    Returns the records afterwards; None when they cannot be read. It never fails the caller's
    read: a session another command holds, or a file that cannot be written, is left for the next
    read.
    """
    try:
        records = sessions.read(paths)
    except SourceUnreadableError:
        return None
    live = [s for s in found if s.live and s.session_id]
    running = {s.session_id for s in live}
    panes = _panes(server, live, records)
    moved = False
    for session in live:
        pane = panes.get(session.pid) if session.pid is not None else None
        old = _job_before(session, records) if session.background else _pane_before(pane, records)
        if not old or old == session.session_id or old in running:
            continue
        if not _same_owner(records, old, session, home_account):
            continue
        with contextlib.suppress(CcError, OSError):
            # Not waited for: a command that holds it is acting on the session right now.
            with keepalive.session_lock(paths, old, wait=0):
                _move(paths, server, old, session, pane)
            moved = True
    if not moved:
        return records
    try:
        return sessions.read(paths)
    except SourceUnreadableError:
        return None


def _same_owner(records: Records, old: str, session: Session, home_account: str) -> bool:
    """Both conversations are cc's to move: on the account the session is seen on."""
    if not sessions.managed(records, old, session.account, home_account):
        return False
    return session.session_id not in records or sessions.managed(
        records, session.session_id, session.account, home_account
    )


def _panes(server: tmux.Server, live: list[Session], records: Records) -> dict[int, tmux.Pane]:
    """Cc's live panes by pid; not read when no live session could be in a pane of cc's."""
    if not any(r.backend == sessions.TMUX for r in records.values()):
        return {}
    if all(s.background for s in live):
        return {}
    try:
        return {p.pid: p for p in server.panes() or () if not p.dead}
    except SourceUnreadableError:
        return {}


def _pane_before(pane: tmux.Pane | None, records: Records) -> str:
    """The conversation the pane's tmux session is named for, when cc started it there."""
    if pane is None:
        return ""
    named = (u for u, r in records.items() if r.backend == sessions.TMUX)
    return next((u for u in named if tmux.session_name(u) == pane.session), "")


def _job_before(session: Session, records: Records) -> str:
    """The conversation cc last knew a background job by.

    A job's id is the start of the conversation it was started with, and stays when the job moves
    on; from there the records' `continued` leads to the last one seen.
    """
    if not session.id:
        return ""
    first = [u for u, r in records.items() if r.backend == sessions.BG and u.startswith(session.id)]
    if len(first) != 1:
        return ""
    at, seen = first[0], {first[0]}
    while (after := records[at].continued) in records and after not in seen:
        at = after
        seen.add(at)
    return at


def _move(
    paths: Paths, server: tmux.Server, old: str, session: Session, pane: tmux.Pane | None
) -> None:
    """The record first: a tmux rename that fails is tried again by the next read."""
    new = session.session_id
    sessions.move(paths, old, new, session.name)
    keepalive.rebind(paths, old, new)
    log = paths.debug_log(new)
    if paths.debug_log(old).exists() and not log.exists():
        log.symlink_to(paths.debug_log(old).name)  # claude keeps writing to the one it was given
    if pane is not None:
        server.rename(pane.id, pane.session, new)
