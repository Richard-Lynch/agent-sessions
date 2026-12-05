"""The registry (spec §6): every source cc reads, joined on Claude's session id, each with a status.

Sources: `claude agents --json [--all]` (the primary), the process table (placing interactive
sessions), the legacy tmux servers (pane pids, read-only), and, for `--all`, the transcripts cc
did not start. A source that does not answer is reported as `cannot read`, and the others are
still used; nothing is ever shown as an empty set because a read failed.
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agent_sessions.claude import legacy_tmux, process_tree, transcripts
from agent_sessions.claude.process import Claude
from agent_sessions.claude.state import TRANSCRIPT_KIND, Session, parse_agents
from agent_sessions.config import Paths
from agent_sessions.errors import ClaudeFailedError, SourceUnreadableError

AGENTS_SOURCE = "claude agents --json"
PROCESS_SOURCE = "process table"
TRANSCRIPTS_SOURCE = "transcripts"
NO_PLACEMENT = "—"  # em dash: a stopped session runs nowhere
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

    @property
    def unreadable(self) -> dict[str, str]:
        return {name: status for name, status in self.sources.items() if status != "ok"}


def read_agents(claude: Claude, *, include_all: bool) -> list[Session]:
    """Every record of `claude agents --json [--all]`, parsed."""
    return parse_agents(claude.agents_json(include_all=include_all))


def _agents(claude: Claude, *, include_all: bool, sources: dict[str, str]) -> list[Session]:
    try:
        sessions = read_agents(claude, include_all=include_all)
    except (SourceUnreadableError, ClaudeFailedError) as error:
        sources[AGENTS_SOURCE] = f"cannot read: {error}"
        return []
    sources[AGENTS_SOURCE] = "ok"
    return sessions


def _table(sources: dict[str, str]) -> process_tree.ProcessTable | None:
    try:
        table = process_tree.read_process_table()
    except SourceUnreadableError as error:
        sources[PROCESS_SOURCE] = str(error)
        return None
    sources[PROCESS_SOURCE] = "ok"
    return table


def _tmux(sources: dict[str, str], directory: Path | None) -> list[legacy_tmux.ServerRead]:
    reads = legacy_tmux.read_servers(directory)
    for read in reads:
        if read.status != legacy_tmux.NOT_PRESENT:
            sources[f"tmux:{read.server}"] = read.status
    return reads


def _epoch_ms(iso: str) -> int | None:
    try:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)
    except ValueError:
        return None


def transcript_session(transcript: transcripts.Transcript) -> Session:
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
    )


def _transcripts(
    paths: Paths, known: set[str], sources: dict[str, str]
) -> list[transcripts.Transcript]:
    if not paths.projects_dir.is_dir():
        sources[TRANSCRIPTS_SOURCE] = "not present"
        return []
    try:
        found, reread = transcripts.scan(paths.projects_dir, paths.transcript_cache)
    except OSError as error:
        sources[TRANSCRIPTS_SOURCE] = f"cannot read: {error}"
        return []
    sources[TRANSCRIPTS_SOURCE] = "ok"
    # `reread` is a cost, not a health: it never joins the source statuses, which `list` exits 2 on.
    del reread
    return [t for t in found if t.session_id not in known]


def read_registry(
    claude: Claude,
    paths: Paths,
    *,
    include_all: bool = False,
    with_transcripts: bool | None = None,
    tmux_dir: Path | None = None,
) -> Registry:
    """Read every source once. Transcripts are read only with `--all` (or when asked for)."""
    sources: dict[str, str] = {}
    sessions = _agents(claude, include_all=include_all, sources=sources)
    table = _table(sources)
    tmux = _tmux(sources, tmux_dir)
    panes = legacy_tmux.pane_pids(tmux)
    placements: dict[str, str] = {}
    last: dict[str, str] = {}
    for session in sessions:
        if session.background:
            placements[session.ref] = process_tree.BACKGROUND if session.live else NO_PLACEMENT
        elif session.pid is None or table is None:
            placements[session.ref] = UNPLACED
        else:
            placements[session.ref] = table.place(session.pid, panes)
    if include_all if with_transcripts is None else with_transcripts:
        known = {s.session_id for s in sessions if s.session_id}
        for transcript in _transcripts(paths, known, sources):
            session = transcript_session(transcript)
            sessions.append(session)
            placements[session.ref] = NO_PLACEMENT
            last[session.ref] = transcript.first_message
    return Registry(
        sessions=sessions, placements=placements, last=last, tmux=tmux, table=table, sources=sources
    )
