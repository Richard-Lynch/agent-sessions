"""The registry (spec §6): every source cc reads, joined on Claude's session id, each with a status.

Sources: `claude agents --json [--all]` (the primary), the process table (placing interactive
sessions and the `claude attach` clients of background ones), the command lines of those clients,
the legacy tmux servers (pane pids, read-only), cc's agents tmux server (its panes, and the clients
attached to its sessions), and, for `--all`, the transcripts cc did not start. A source that
does not answer is reported as `cannot read`, and the others are still used; nothing is ever
shown as an empty set because a read failed.
"""

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_sessions import sessions as records_
from agent_sessions.claude import attach_pty, legacy_tmux, process_tree, subagents, transcripts
from agent_sessions.claude import tmux as tmux_
from agent_sessions.claude.process import Claude
from agent_sessions.claude.state import RECORD_KIND, TRANSCRIPT_KIND, Session, parse_agents
from agent_sessions.config import Paths
from agent_sessions.errors import ClaudeFailedError, SourceUnreadableError

AGENTS_SOURCE = "claude agents --json"
PROCESS_SOURCE = "process table"
CLIENTS_SOURCE = "attach clients"
TMUX_CLIENTS_SOURCE = "tmux clients"
TRANSCRIPTS_SOURCE = "transcripts"
SUBAGENTS_SOURCE = "subagents"
NO_PLACEMENT = "—"  # em dash: a stopped session runs nowhere
TMUX_PLACEMENT = "tmux"  # a pane of cc's own agents tmux server
UNPLACED = "? (external)"  # the process table could not be read
PANE_GONE = "tmux pane gone"  # live, cc's tmux record, but on no pane of the agents server
PANE_UNREAD = "tmux (cannot tell)"  # cc's tmux record; the agents server did not answer
TMUX_PLACEMENTS = frozenset({TMUX_PLACEMENT, PANE_GONE, PANE_UNREAD})  # BACKEND tmux


@dataclass(frozen=True)
class Client:
    """A `claude attach` client of a background session: its pid, and where it runs."""

    pid: int
    where: str  # `iTerm`, `VS Code`, `tmux:cc`, `Unknown` (process_tree.client_where)


@dataclass(frozen=True)
class Registry:
    """What the sources said, and how each read went."""

    sessions: list[Session]
    placements: dict[str, str]  # Session.ref → WHERE
    last: dict[str, str]  # Session.ref → the LAST column (a transcript's first message)
    tmux: list[legacy_tmux.ServerRead]
    table: process_tree.ProcessTable | None
    sources: dict[str, str] = field(default_factory=dict)
    # A record left out because another one stands for its conversation: its ref → the kept
    # one's, so a stopped job's short id still names the conversation (issue #13 §5 REF). By
    # account too: short ids are only unique within one.
    aliases: dict[tuple[str, str], str] = field(default_factory=dict)
    bg_ids: dict[str, str] = field(default_factory=dict)  # kept ref → its conversation's job id
    managed: frozenset[str] = frozenset()  # the uuids sessions.json records (issue #13 §1)
    # Those whose session runs another conversation now (`Record.continued`): its name is theirs
    # only when nothing else has it.
    continued: frozenset[str] = frozenset()
    # A live background session's ref → its attach clients (none: absent); None when they could
    # not be read, which must never look like "nobody attached".
    attached: dict[str, tuple[Client, ...]] | None = field(default_factory=dict)
    # The same for a live session on cc's agents tmux server: the terminals attached to its tmux
    # session (issue #79), from one `list-clients` per listing; None when they could not be read.
    tmux_attached: dict[str, tuple[Client, ...]] | None = field(default_factory=dict)
    # Session.ref → its background subagents running now (issue #65); a live session with none
    # is left out.
    agents: dict[str, int] = field(default_factory=dict)
    # Session.ref → (the agent's last reply, the user's last message), ISO or "" (issue #57).
    messages: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Account → the ids of its background jobs running now, every one of them: two jobs on one
    # conversation leave one row (`by_conversation`), but both run.
    running_jobs: dict[str, frozenset[str]] = field(default_factory=dict)

    @property
    def unreadable(self) -> dict[str, str]:
        return {name: status for name, status in self.sources.items() if status != "ok"}


@dataclass(frozen=True)
class Lister:
    """One account's sources: its `claude` (environment set) and its transcripts.

    With no `[accounts]` there is one, with account "" and the source names cc always used.
    """

    account: str
    claude: Claude
    projects_dir: Path
    transcript_cache: Path

    def source(self, base: str) -> str:
        return f"{base} [{self.account}]" if self.account else base


@dataclass
class _Slot[T]:
    """One read's outcome, taken at most once: its value, or the failure to report again."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    value: list[T] = field(default_factory=list)  # one item once read
    failure: SourceUnreadableError | ClaudeFailedError | None = None

    def get(self, read: Callable[[], T]) -> T:
        with self.lock:
            if not self.value and self.failure is None:
                try:
                    self.value.append(read())
                except (SourceUnreadableError, ClaudeFailedError) as error:
                    self.failure = error  # a failed read is shared as that failure, never as empty
        if self.failure is not None:
            raise self.failure
        return self.value[0]


class Reading:
    """What ONE read-only command read of `claude agents` and `ps`, shared by its parts.

    A command makes one, for the one mode it lists in (`include_all`), and passes it, explicitly,
    to every part that would read the same source (`list_sessions`, the caller's identity, the
    crew approvals): `claude agents` then runs once per account. A part that needs only the live
    sessions (who the caller is) asks for them from that one list, which holds the same live
    records, with the same fields, in either mode. Pass none and the part reads for itself, so
    nothing shares by accident.

    Never keep one past its command, never store it on a long-lived object (the MCP server, the
    supervisor) and never use it where a command acts: after a start, stop, resume, send, move,
    heal or remove, and inside a waiting loop, read the real state again. It saves nothing to disk.
    The listing reconciles moved conversations (`follow`) once per reading, with the first list.
    """

    def __init__(self, *, include_all: bool) -> None:
        self.include_all = include_all
        self._lock = threading.Lock()
        self._agents: dict[str, _Slot[list[Session]]] = {}
        self._followed = False
        self._table: _Slot[process_tree.ProcessTable] = _Slot()
        self._lines: _Slot[dict[int, str]] = _Slot()

    def agents(self, lister: "Lister", *, include_all: bool) -> list[Session]:
        """`lister`'s account's records, read at most once; only in the mode this reading is for."""
        if include_all != self.include_all:
            msg = f"a reading made for include_all={self.include_all} was asked for {include_all}"
            raise ValueError(msg)
        with self._lock:
            slot = self._agents.setdefault(lister.account, _Slot())
        return list(
            slot.get(
                lambda: read_agents(lister.claude, include_all=include_all, account=lister.account)
            )
        )

    def claim_follow(self) -> bool:
        """True once: the one part that reconciles moved conversations with the list as read."""
        with self._lock:
            first = not self._followed
            self._followed = True
        return first

    def process_table(self) -> process_tree.ProcessTable:
        return self._table.get(process_tree.read_process_table)

    def command_lines(self) -> dict[int, str]:
        return dict(self._lines.get(process_tree.command_lines))


def read_agents(claude: Claude, *, include_all: bool, account: str = "") -> list[Session]:
    """Every record of `claude agents --json [--all]`, parsed and tagged with `account`."""
    return parse_agents(claude.agents_json(include_all=include_all), account)


def _agents_of(
    lister: Lister, *, include_all: bool, reads: Reading | None = None
) -> tuple[list[Session], str]:
    try:
        if reads is None:
            sessions = read_agents(lister.claude, include_all=include_all, account=lister.account)
        else:
            sessions = reads.agents(lister, include_all=include_all)
    except (SourceUnreadableError, ClaudeFailedError) as error:
        return [], f"cannot read: {error}"
    return sessions, "ok"


def _agents(
    listers: tuple[Lister, ...],
    *,
    include_all: bool,
    sources: dict[str, str],
    reads: Reading | None = None,
) -> list[Session]:
    """Every account's listing, read in parallel (one `claude` call each)."""
    if len(listers) == 1:
        reads_of = [_agents_of(listers[0], include_all=include_all, reads=reads)]
    else:
        with ThreadPoolExecutor(max_workers=len(listers)) as pool:
            reads_of = list(
                pool.map(lambda x: _agents_of(x, include_all=include_all, reads=reads), listers)
            )
    sessions: list[Session] = []
    for lister, (found, status) in zip(listers, reads_of, strict=True):
        sources[lister.source(AGENTS_SOURCE)] = status
        sessions.extend(found)
    return sessions


def _table(
    sources: dict[str, str], reads: Reading | None = None
) -> process_tree.ProcessTable | None:
    try:
        table = reads.process_table() if reads else process_tree.read_process_table()
    except SourceUnreadableError as error:
        sources[PROCESS_SOURCE] = str(error)
        return None
    sources[PROCESS_SOURCE] = "ok"
    return table


def _clients(
    sessions: list[Session],
    table: process_tree.ProcessTable | None,
    sources: dict[str, str],
    reads: Reading | None = None,
) -> dict[str, list[int]] | None:
    """`claude attach` clients by target, from one `ps -o args=` per listing (never per session).

    None when they cannot be read or placed; nothing is read when no background session is live.
    """
    if not any(s.background and s.live for s in sessions):
        return {}
    if table is None:  # the process table's own failure is already in `sources`
        return None
    try:
        lines = reads.command_lines() if reads else process_tree.command_lines()
    except SourceUnreadableError as error:
        sources[CLIENTS_SOURCE] = str(error)
        return None
    sources[CLIENTS_SOURCE] = "ok"
    return process_tree.attach_clients(lines, attach_pty.helper_pids(table))


def clients_of(session: Session, clients: dict[str, list[int]]) -> list[int]:
    """This session's pids in `clients` (attach target → pids): by short id, uuid or name."""
    targets = {session.id, session.session_id, session.name} - {""}
    return sorted({pid for target in targets for pid in clients.get(target, [])})


def _attached(
    sessions: list[Session],
    clients: dict[str, list[int]] | None,
    table: process_tree.ProcessTable | None,
    panes: dict[int, str],
) -> dict[str, tuple[Client, ...]] | None:
    """Each live background session's clients, placed like interactive sessions are."""
    if clients is None:
        return None
    return _placed(
        {s.ref: clients_of(s, clients) for s in sessions if s.background and s.live}, table, panes
    )


def _placed(
    pids: dict[str, list[int]] | None,
    table: process_tree.ProcessTable | None,
    panes: dict[int, str],
) -> dict[str, tuple[Client, ...]] | None:
    """Each session's client pids (ref → pids) placed with the process table; None unreadable."""
    if pids is None or table is None:
        return None if pids is None else {}
    found: dict[str, tuple[Client, ...]] = {}
    for ref, mine in pids.items():
        if mine:
            found[ref] = tuple(
                Client(pid, process_tree.client_where(table.place(pid, panes))) for pid in mine
            )
    return found


def _tmux_clients(
    server: tmux_.Server | None,
    on_tmux: list[Session],
    table: process_tree.ProcessTable | None,
    sources: dict[str, str],
) -> dict[str, list[int]] | None:
    """Each live tmux-backed session's client pids (issue #79): ref → pids; None unreadable.

    One `list-clients` for the whole agents server, never one per session, and none at all when
    no session runs on it. With no process table the clients cannot be placed: None, not read.
    """
    if server is None or not on_tmux:
        return {}
    if table is None:  # the process table's own failure is already in `sources`
        return None
    try:
        clients = server.clients()
    except SourceUnreadableError as error:
        status = str(error)
        sources[TMUX_CLIENTS_SOURCE] = (
            status if status.startswith("cannot read") else f"cannot read: {status}"
        )
        return None
    sources[TMUX_CLIENTS_SOURCE] = "ok"
    return {
        s.ref: [c.pid for c in clients.get(tmux_.session_name(s.session_id), ())] for s in on_tmux
    }


def _tmux(
    sources: dict[str, str], directory: Path | None, skip: frozenset[str] = frozenset()
) -> list[legacy_tmux.ServerRead]:
    reads = legacy_tmux.read_servers(directory, skip)
    for read in reads:
        if read.status != legacy_tmux.NOT_PRESENT:
            sources[f"tmux:{read.server}"] = read.status
    return reads


def _epoch_ms(iso: str) -> int | None:
    try:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)
    except ValueError:
        return None


def transcript_session(transcript: transcripts.Transcript, account: str = "") -> Session:
    """A transcript as a `Session` row: stopped, placed nowhere, resumable by its uuid."""
    return Session(
        kind=TRANSCRIPT_KIND,
        id="",
        session_id=transcript.session_id,
        name=transcript.name,
        cwd=transcript.cwd,
        pid=None,
        status=None,
        raw_state=TRANSCRIPT_KIND,
        started_at_ms=_epoch_ms(transcript.last_activity) or int(transcript.mtime * 1000),
        account=account,
    )


def _transcripts(
    lister: Lister, known: set[str], sources: dict[str, str]
) -> list[transcripts.Transcript]:
    source = lister.source(TRANSCRIPTS_SOURCE)
    if not lister.projects_dir.is_dir():
        sources[source] = "not present"
        return []
    try:
        found, reread, problems = transcripts.scan(lister.projects_dir, lister.transcript_cache)
    except OSError as error:
        sources[source] = f"cannot read: {error}"
        return []
    # What was readable is listed either way: a folder that cannot be read is a source error,
    # never "no transcripts", and never hides the history in the others.
    sources[source] = f"cannot read: {'; '.join(problems)}" if problems else "ok"
    # `reread` is a cost, not a health: it never joins the source statuses, which `list` exits 2 on.
    del reread
    return [t for t in found if t.session_id not in known]


def message_times(
    listers: tuple[Lister, ...], sessions: list[Session]
) -> dict[str, tuple[str, str]]:
    """Each session's last agent and user message times, from its transcript (when it has one).

    Best effort: a transcript that cannot be found or read leaves its session out, and the
    columns show `-`; it is never a source status (`list` exits 2 on those).
    """
    times: dict[str, tuple[str, str]] = {}
    for lister in listers:
        mine = [s for s in sessions if s.session_id and s.account == lister.account]
        wanted = {s.session_id: s.cwd for s in mine}
        try:
            found = transcripts.lookup(lister.projects_dir, lister.transcript_cache, wanted)
        except (OSError, SourceUnreadableError):
            continue
        for session in mine:
            transcript = found.get(session.session_id)
            if transcript is not None:
                times[session.ref] = (transcript.last_agent_at, transcript.last_user_at)
    return times


def _rank(session: Session) -> tuple[bool, bool, int]:
    return (not session.live, not session.background, -(session.started_at_ms or 0))


def running_jobs(found: list[Session]) -> dict[str, frozenset[str]]:
    """The ids of the jobs running now, by account, among every record read (none left out)."""
    out: dict[str, set[str]] = {}
    for session in found:
        if session.live and session.id:
            out.setdefault(session.account, set()).add(session.id)
    return {name: frozenset(ids) for name, ids in out.items()}


def by_conversation(
    sessions: list[Session],
) -> tuple[list[Session], dict[tuple[str, str], str], dict[str, str]]:
    """One record per (account, conversation uuid): rows keyed by uuid (issue #13 §5).

    The one kept is the live record, else a background one, else the newest; the others are left
    out, each (account, ref) mapped to the kept one's ref. Also returned: the job id (a background
    record's short id) of every kept record that has one, live or ended.
    """
    groups: dict[tuple[str, str], list[Session]] = {}
    for session in sessions:
        if session.session_id:
            groups.setdefault((session.account, session.session_id), []).append(session)
    kept: set[int] = set()
    aliases: dict[tuple[str, str], str] = {}
    bg_ids: dict[str, str] = {}
    for group in groups.values():
        best = min(group, key=_rank)
        kept.add(id(best))
        jobs = sorted((s for s in group if s.background and s.id), key=_rank)
        if jobs:
            bg_ids[best.ref] = jobs[0].id
        aliases.update(
            {(s.account, s.ref): best.ref for s in group if s is not best and s.ref != best.ref}
        )
    rows = [s for s in sessions if not s.session_id or id(s) in kept]
    return rows, aliases, bg_ids


def _agents_panes(
    server: tmux_.Server | None, sources: dict[str, str]
) -> dict[int, tmux_.Pane] | None:
    """Live pane pid -> pane on cc's agents server (issue #13 §3); None when it did not answer."""
    if server is None:
        return {}
    try:
        panes = server.panes()
    except SourceUnreadableError as error:
        sources[f"tmux:{server.name}"] = str(error)
        return None
    if panes is None:
        return {}
    sources[f"tmux:{server.name}"] = "ok"
    return {pane.pid: pane for pane in panes if not pane.dead}


def on_agents(session: Session, pane: tmux_.Pane | None) -> bool:
    """Is `pane` (the one whose pid is the session's) one of cc's own panes for it?

    Only cc's own: in the tmux session named for this conversation, or tagged with a conversation
    and in that conversation's tmux session. A claude someone started in another pane of the
    server is external. The tag alone is not trusted: a `ccs new` run from inside a pane of the
    server once tagged the caller's pane instead of the new one (issue #117).
    """
    if pane is None:
        return False
    if session.session_id and pane.session == tmux_.session_name(session.session_id):
        return True
    return bool(pane.uuid) and pane.session == tmux_.session_name(pane.uuid)


def _tmux_record(records: dict[str, records_.Record], session: Session, home_account: str) -> bool:
    """Is the session one cc started on tmux (its record, on the account it is seen on)?"""
    record = records.get(session.session_id) if session.session_id else None
    return (
        record is not None
        and record.backend == records_.TMUX
        and records_.managed(records, session.session_id, session.account, home_account)
    )


def _place(
    session: Session,
    table: process_tree.ProcessTable | None,
    panes: dict[int, str],
    agents_pids: dict[int, tmux_.Pane] | None,
    *,
    ours: bool,
) -> str:
    """Where an interactive session runs. `ours`: it has cc's tmux record."""
    if session.pid is not None and on_agents(session, (agents_pids or {}).get(session.pid)):
        return TMUX_PLACEMENT
    if session.live and ours:
        # cc's own tmux session is never `Unknown (external)` (issue #117): its pane is gone, or
        # the agents server did not answer (`sources` says why). Unless the process really runs
        # elsewhere (stopped, then resumed by hand in iTerm or VS Code): then say where.
        if session.pid is not None and table is not None:
            elsewhere = table.place(session.pid, panes)
            if elsewhere != process_tree.UNKNOWN_EXTERNAL:
                return elsewhere
        return PANE_GONE if agents_pids is not None else PANE_UNREAD
    if session.pid is None or table is None:
        return UNPLACED
    return table.place(session.pid, panes)


def record_sessions(
    records: dict[str, records_.Record], known: list[Session], home_account: str = ""
) -> list[Session]:
    """Rows for the tmux sessions cc manages that claude no longer lists: stopped, resumable."""
    seen = {(s.account, s.session_id) for s in known}
    rows: list[Session] = []
    for uuid, record in records.items():
        account = record.owner(home_account)
        if record.backend != records_.TMUX or record.conflict or (account, uuid) in seen:
            continue
        if (
            record.continued in records
        ):  # its session runs another conversation now (`/clear`): history
            continue
        rows.append(
            Session(
                kind=RECORD_KIND,
                id="",
                session_id=uuid,
                name=record.name,
                cwd=record.dir,
                pid=None,
                status=None,
                raw_state=None,
                started_at_ms=_epoch_ms(record.since),
                account=account,
            )
        )
    return rows


def _running_agents(
    listers: tuple[Lister, ...], sessions: list[Session], sources: dict[str, str]
) -> dict[str, int]:
    """Each live session's running background subagents, from its account's transcripts.

    A session whose folder cannot be read counts 0 and the others are still read; the account's
    source reports the first such error.
    """
    now = time.time()
    found: dict[str, int] = {}
    for lister in listers:
        source = lister.source(SUBAGENTS_SOURCE)
        mine = [s for s in sessions if s.live and s.account == lister.account and s.session_id]
        if not mine or not lister.projects_dir.is_dir():
            continue
        sources[source] = "ok"
        for session in mine:
            try:
                count = subagents.running_agents(
                    lister.projects_dir,
                    session.session_id,
                    session.cwd,
                    session.started_at_ms,
                    now,
                )
            except OSError as error:
                if sources[source] == "ok":
                    sources[source] = f"cannot read: {error}"
                continue
            if count:
                found[session.ref] = count
    return found


def read_registry(  # ruff: ignore[too-many-arguments] one keyword per source
    claude: Claude,
    paths: Paths,
    *,
    include_all: bool = False,
    with_transcripts: bool | None = None,
    tmux_dir: Path | None = None,
    listers: tuple[Lister, ...] | None = None,
    agents: tmux_.Server | None = None,
    records: dict[str, records_.Record] | None = None,
    home_account: str = "",
    with_subagents: bool = True,
    follow: Callable[[list[Session]], dict[str, records_.Record] | None] | None = None,
    reads: Reading | None = None,
) -> Registry:
    """Read every source once. Transcripts are read only with `--all` (or when asked for).

    `with_subagents=False` skips counting background subagents (`agents` stays empty): for an
    action that needs only Claude's own state, never for a listing or a row an agent is shown.

    `follow` is told what claude lists before anything is placed, and returns the records as they
    are once each session's has moved to the conversation it runs now (`follow.follow`).

    `listers` gives one per account (multi-account mode); by default the one `claude` and the
    fixed `~/.claude/projects`. A transcript read joins with its message times (`messages`);
    `message_times` looks up the others'.
    """
    sources: dict[str, str] = {}
    if listers is None:
        listers = (Lister("", claude, paths.projects_dir, paths.transcript_cache),)
    every = _agents(listers, include_all=include_all, sources=sources, reads=reads)
    running = running_jobs(every)
    sessions, aliases, bg_ids = by_conversation(every)
    if follow is not None:
        records = follow(sessions)
    table = _table(sources, reads)
    tmux = _tmux(sources, tmux_dir, frozenset({agents.name}) if agents else frozenset())
    panes = legacy_tmux.pane_pids(tmux)
    clients = _clients(sessions, table, sources, reads)
    agents_pids = _agents_panes(agents, sources)
    # Where a client runs: a pane of a legacy server, or of cc's own (read just above, so no extra
    # tmux call). `panes` alone stays what places sessions. An unreadable agents server adds none.
    client_panes = {**panes, **{pid: agents.name for pid in agents_pids or () if agents}}
    attached = _attached(sessions, clients, table, client_panes)
    placements: dict[str, str] = {}
    last: dict[str, str] = {}
    for session in sessions:
        if session.background:
            placements[session.ref] = process_tree.BACKGROUND if session.live else NO_PLACEMENT
        else:
            ours = agents is not None and _tmux_record(records or {}, session, home_account)
            placements[session.ref] = _place(session, table, panes, agents_pids, ours=ours)
    on_tmux = [s for s in sessions if placements[s.ref] == TMUX_PLACEMENT]
    tmux_attached = _placed(_tmux_clients(agents, on_tmux, table, sources), table, client_panes)
    agents_running = _running_agents(listers, sessions, sources) if with_subagents else {}
    for row in record_sessions(records or {}, sessions, home_account):
        sessions.append(row)
        placements[row.ref] = NO_PLACEMENT
    messages: dict[str, tuple[str, str]] = {}
    if include_all if with_transcripts is None else with_transcripts:
        for lister in listers:
            # Known within the same account only: a conversation copied by hand into a second
            # account shows up twice, and `resume` refuses to guess between them.
            known = {s.session_id for s in sessions if s.session_id and s.account == lister.account}
            for transcript in _transcripts(lister, known, sources):
                session = transcript_session(transcript, lister.account)
                sessions.append(session)
                placements[session.ref] = NO_PLACEMENT
                last[session.ref] = transcript.first_message
                messages[session.ref] = (transcript.last_agent_at, transcript.last_user_at)
    return Registry(
        sessions=sessions,
        placements=placements,
        last=last,
        tmux=tmux,
        table=table,
        sources=sources,
        aliases=aliases,
        bg_ids=bg_ids,
        attached=attached,
        tmux_attached=tmux_attached,
        managed=frozenset(records or ()),
        continued=frozenset(
            u for u, r in (records or {}).items() if r.continued in (records or {})
        ),
        agents=agents_running,
        messages=messages,
        running_jobs=running,
    )
