"""A session that moved to another conversation stays the same session (agent-sessions issue 195).

`/clear` and `/resume` inside Claude Code change the conversation a running process works on. The
process, its tmux pane and its background job stay; the conversation id, which cc keys everything
by, does not. So whenever cc reads claude's listing, it looks for its own sessions that now run
another id, and moves what is kept by id: the record, the keepalive binding, the debug log's name,
and the tmux session's name and tag.

The record's name is a cache too: a `/rename` typed in Claude (or on the phone) is saved here, so
the session keeps its name once it has stopped (agent-sessions issue 283).

A `/resume` into a conversation that is another session's is not followed: see
`sessions.is_same_session`.
"""

import contextlib
from collections import Counter
from collections.abc import Callable
from dataclasses import replace

from agent_sessions import keepalive, sessions
from agent_sessions.claude import tmux
from agent_sessions.claude.state import Session
from agent_sessions.config import Paths
from agent_sessions.errors import CcError, SourceUnreadableError

Records = dict[str, sessions.Record]


def follow(
    paths: Paths,
    server: tmux.Server,
    found: list[Session],
    home_account: str = "",
    titled: Callable[[Session], str] = lambda _: "",
) -> Records | None:
    """Move what cc keeps for each session in `found` that runs another conversation now.

    `titled` reads the newest name in a session's conversation file; asked only when a name differs.

    Returns the records afterwards; None when they cannot be read. It never fails the caller's
    read: a session another command holds, or a file that cannot be written, is left for the next
    read.
    """
    try:
        records = sessions.read(paths)
    except SourceUnreadableError:
        return None
    live = [s for s in found if s.live and s.session_id]
    running = Counter(s.session_id for s in live)
    panes = _panes(server, live, records)
    server.label_all(panes)
    moved = _save_names(paths, records, live, home_account, titled)
    for session in live:
        new = session.session_id
        pane = _live_pane(panes, session.pid)
        old = _job_before(session, records) if session.background else _pane_before(pane, records)
        # `old` runs: this is another process. `new` runs twice: it is not this one's alone.
        if not old or old == new or old in running or running[new] > 1:
            continue
        if not _same_owner(records, old, session, home_account):
            continue
        if not sessions.is_same_session(records, old, new):
            continue  # a `/resume` into another session's conversation: left as it is
        moved = True
        # Neither is waited for: a command that holds one is acting on the session right now. A
        # `resume` of `new` holds it until its record says so: that is a start, not a move.
        with (
            contextlib.suppress(CcError, OSError),
            keepalive.session_lock(paths, old, wait=0),
            keepalive.session_lock(paths, new, wait=0),
        ):
            # Read again: a command may have finished between the first read and the locks.
            if not sessions.is_same_session(sessions.read(paths), old, new):
                continue
            _move(paths, old, session)
            if pane is not None:
                _rename(server, panes, pane, new)
    if not moved:
        return records
    try:
        return sessions.read(paths)
    except SourceUnreadableError:
        return None


def _save_names(
    paths: Paths,
    records: Records,
    live: list[Session],
    home_account: str,
    titled: Callable[[Session], str],
) -> bool:
    """Save each live session's name where cc's record has another; whether any was tried.

    The listing can be older than the record (a rename since it was read), so the conversation
    file says which of the two names is the newer; the listing's counts only when it has none.
    """
    tried = False
    for session in live:
        uuid, name = session.session_id, session.name
        if not name or not sessions.managed(records, uuid, session.account, home_account):
            continue
        if records[uuid].name == name:
            continue
        name = titled(session) or name
        if records[uuid].name != name:
            tried = True
            save_name(paths, uuid, name)
    return tried


def save_name(paths: Paths, uuid: str, name: str) -> None:
    """Record the session's new name; left for later when a command holds it or it cannot be."""
    with contextlib.suppress(CcError, OSError), keepalive.session_lock(paths, uuid, wait=0):
        sessions.update(paths, uuid, lambda r: None if r is None else replace(r, name=name), wait=0)


def _same_owner(records: Records, old: str, session: Session, home_account: str) -> bool:
    """Both conversations are cc's to move: on the account the session is seen on."""
    if not sessions.managed(records, old, session.account, home_account):
        return False
    return session.session_id not in records or sessions.managed(
        records, session.session_id, session.account, home_account
    )


def _panes(server: tmux.Server, live: list[Session], records: Records) -> tuple[tmux.Pane, ...]:
    """The agents server's panes; not read when no live session could be in one of cc's."""
    if not any(r.backend == sessions.TMUX for r in records.values()):
        return ()
    if all(s.background for s in live):
        return ()
    try:
        return server.panes() or ()
    except SourceUnreadableError:
        return ()


def _live_pane(panes: tuple[tmux.Pane, ...], pid: int | None) -> tmux.Pane | None:
    return next((p for p in panes if not p.dead and p.pid == pid), None)


def _pane_before(pane: tmux.Pane | None, records: Records) -> str:
    """The conversation cc started the pane for: by its tag, in the tmux session named for it.

    Both, so that a claude the user runs in another window of that tmux session is never taken
    for cc's.
    """
    if pane is None or pane.session != tmux.session_name(pane.uuid):
        return ""
    record = records.get(pane.uuid)
    return pane.uuid if record is not None and record.backend == sessions.TMUX else ""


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


def _move(paths: Paths, old: str, session: Session) -> None:
    """The record last: while it has not moved, the next read does all of this again."""
    new = session.session_id
    keepalive.rebind(paths, old, new)
    log = paths.debug_log(new)
    if paths.debug_log(old).exists() and not log.exists():
        log.symlink_to(paths.debug_log(old).name)  # claude keeps writing to the one it was given
    sessions.move(paths, old, new, session.name)


def _rename(server: tmux.Server, panes: tuple[tmux.Pane, ...], pane: tmux.Pane, uuid: str) -> None:
    """Name the pane's tmux session for `uuid`; a failure is tried again by the next read.

    A dead pane `uuid` left behind when it last ran would keep the name: it goes first.
    """
    for other in panes:
        if other.session == tmux.session_name(uuid) and other.dead:
            server.kill_if_dead(other.id)
    server.rename(pane.id, pane.session, uuid)
