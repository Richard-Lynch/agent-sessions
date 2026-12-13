"""The registry (spec §6): every source cc reads, joined on Claude's session id, each with a status.

Sources: `claude agents --json [--all]` (the primary), the process table (placing interactive
sessions), the legacy tmux servers (pane pids, read-only), and, for `--all`, the transcripts cc
did not start. A source that does not answer is reported as `cannot read`, and the others are
still used; nothing is ever shown as an empty set because a read failed.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_sessions import sessions as records_
from agent_sessions.claude import legacy_tmux, process_tree, subagents, transcripts
from agent_sessions.claude import tmux as tmux_
from agent_sessions.claude.process import Claude
from agent_sessions.claude.state import RECORD_KIND, TRANSCRIPT_KIND, Session, parse_agents
from agent_sessions.config import Paths
from agent_sessions.errors import ClaudeFailedError, SourceUnreadableError

AGENTS_SOURCE = "claude agents --json"
PROCESS_SOURCE = "process table"
TRANSCRIPTS_SOURCE = "transcripts"
SUBAGENTS_SOURCE = "subagents"
NO_PLACEMENT = "—"  # em dash: a stopped session runs nowhere
TMUX_PLACEMENT = "tmux"  # a pane of cc's own agents tmux server
UNPLACED = "? (external)"  # the process table could not be read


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
    # one's, so a stopped job's short id still names the conversation (issue #13 §5 REF).
    aliases: dict[str, str] = field(default_factory=dict)
    bg_ids: dict[str, str] = field(default_factory=dict)  # kept ref → its conversation's job id
    managed: frozenset[str] = frozenset()  # the uuids sessions.json records (issue #13 §1)
    # Session.ref → its background subagents running now (issue #65); a live session with none
    # is left out.
    agents: dict[str, int] = field(default_factory=dict)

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


def read_agents(claude: Claude, *, include_all: bool, account: str = "") -> list[Session]:
    """Every record of `claude agents --json [--all]`, parsed and tagged with `account`."""
    return parse_agents(claude.agents_json(include_all=include_all), account)


def _agents_of(lister: Lister, *, include_all: bool) -> tuple[list[Session], str]:
    try:
        sessions = read_agents(lister.claude, include_all=include_all, account=lister.account)
    except (SourceUnreadableError, ClaudeFailedError) as error:
        return [], f"cannot read: {error}"
    return sessions, "ok"


def _agents(
    listers: tuple[Lister, ...], *, include_all: bool, sources: dict[str, str]
) -> list[Session]:
    """Every account's listing, read in parallel (one `claude` call each)."""
    if len(listers) == 1:
        reads = [_agents_of(listers[0], include_all=include_all)]
    else:
        with ThreadPoolExecutor(max_workers=len(listers)) as pool:
            reads = list(pool.map(lambda x: _agents_of(x, include_all=include_all), listers))
    sessions: list[Session] = []
    for lister, (found, status) in zip(listers, reads, strict=True):
        sources[lister.source(AGENTS_SOURCE)] = status
        sessions.extend(found)
    return sessions


def _table(sources: dict[str, str]) -> process_tree.ProcessTable | None:
    try:
        table = process_tree.read_process_table()
    except SourceUnreadableError as error:
        sources[PROCESS_SOURCE] = str(error)
        return None
    sources[PROCESS_SOURCE] = "ok"
    return table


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
        found, reread = transcripts.scan(lister.projects_dir, lister.transcript_cache)
    except OSError as error:
        sources[source] = f"cannot read: {error}"
        return []
    sources[source] = "ok"
    # `reread` is a cost, not a health: it never joins the source statuses, which `list` exits 2 on.
    del reread
    return [t for t in found if t.session_id not in known]


def _rank(session: Session) -> tuple[bool, bool, int]:
    return (not session.live, not session.background, -(session.started_at_ms or 0))


def by_conversation(
    sessions: list[Session],
) -> tuple[list[Session], dict[str, str], dict[str, str]]:
    """One record per (account, conversation uuid): rows keyed by uuid (issue #13 §5).

    The one kept is the live record, else a background one, else the newest; the others are left
    out, each ref mapped to the kept one's. Also returned: the job id (a background record's short
    id) of every kept record that has one, live or ended.
    """
    groups: dict[tuple[str, str], list[Session]] = {}
    for session in sessions:
        if session.session_id:
            groups.setdefault((session.account, session.session_id), []).append(session)
    kept: set[int] = set()
    aliases: dict[str, str] = {}
    bg_ids: dict[str, str] = {}
    for group in groups.values():
        best = min(group, key=_rank)
        kept.add(id(best))
        jobs = sorted((s for s in group if s.background and s.id), key=_rank)
        if jobs:
            bg_ids[best.ref] = jobs[0].id
        aliases.update({s.ref: best.ref for s in group if s is not best and s.ref != best.ref})
    rows = [s for s in sessions if not s.session_id or id(s) in kept]
    return rows, aliases, bg_ids


def _agents_panes(server: tmux_.Server | None, sources: dict[str, str]) -> dict[int, str]:
    """Live pane pid -> server name on cc's agents server (issue #13 §3); none when not running."""
    if server is None:
        return {}
    try:
        panes = server.panes()
    except SourceUnreadableError as error:
        sources[f"tmux:{server.name}"] = str(error)
        return {}
    if panes is None:
        return {}
    sources[f"tmux:{server.name}"] = "ok"
    # Only cc's own panes: tagged with a conversation and in that conversation's session. A
    # claude someone started in another pane of the server is external, not a tmux session.
    return {
        pane.pid: server.name
        for pane in panes
        if not pane.dead and pane.uuid and pane.session == tmux_.session_name(pane.uuid)
    }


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
    """Each live session's running background subagents, from its account's transcripts."""
    now = time.time()
    found: dict[str, int] = {}
    for lister in listers:
        source = lister.source(SUBAGENTS_SOURCE)
        mine = [s for s in sessions if s.live and s.account == lister.account and s.session_id]
        if not mine or not lister.projects_dir.is_dir():
            continue
        try:
            for session in mine:
                count = subagents.running_agents(
                    lister.projects_dir,
                    session.session_id,
                    session.cwd,
                    session.started_at_ms,
                    now,
                )
                if count:
                    found[session.ref] = count
        except OSError as error:
            sources[source] = f"cannot read: {error}"
            continue
        sources[source] = "ok"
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
) -> Registry:
    """Read every source once. Transcripts are read only with `--all` (or when asked for).

    `listers` gives one per account (multi-account mode); by default the one `claude` and the
    fixed `~/.claude/projects`.
    """
    sources: dict[str, str] = {}
    if listers is None:
        listers = (Lister("", claude, paths.projects_dir, paths.transcript_cache),)
    sessions, aliases, bg_ids = by_conversation(
        _agents(listers, include_all=include_all, sources=sources)
    )
    table = _table(sources)
    tmux = _tmux(sources, tmux_dir, frozenset({agents.name}) if agents else frozenset())
    panes = legacy_tmux.pane_pids(tmux)
    agents_pids = _agents_panes(agents, sources)
    placements: dict[str, str] = {}
    last: dict[str, str] = {}
    for session in sessions:
        if session.background:
            placements[session.ref] = process_tree.BACKGROUND if session.live else NO_PLACEMENT
        elif session.pid is not None and session.pid in agents_pids:
            placements[session.ref] = TMUX_PLACEMENT
        elif session.pid is None or table is None:
            placements[session.ref] = UNPLACED
        else:
            placements[session.ref] = table.place(session.pid, panes)
    agents_running = _running_agents(listers, sessions, sources)
    for row in record_sessions(records or {}, sessions, home_account):
        sessions.append(row)
        placements[row.ref] = NO_PLACEMENT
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
    return Registry(
        sessions=sessions,
        placements=placements,
        last=last,
        tmux=tmux,
        table=table,
        sources=sources,
        aliases=aliases,
        bg_ids=bg_ids,
        managed=frozenset(records or ()),
        agents=agents_running,
    )
