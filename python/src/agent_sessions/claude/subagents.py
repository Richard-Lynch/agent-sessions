"""The background subagents a live session is running, from its transcript folder (issue #65).

Claude keeps one `<projects>/<encoded cwd>/<uuid>/subagents/agent-<id>.meta.json` per subagent
(the Agent tool), next to the subagent's own `agent-<id>.jsonl` transcript. Recorded on Claude Code
2.1.311 (2026-12-13), the meta says `"requestShape": "background"` for a background subagent and
gains `"finished": true` when the subagent ends. A teammate (a meta with `teamName`) never gains
`finished`: it idles between messages instead.

So a subagent counts as running when its meta is a background one without `finished`, its
transcript was written since the session's process started (a meta left by an earlier process that
died mid-run is not running now; a session whose start is unknown counts none), in the last
`RECENT` seconds (a subagent stopped or crashed inside a live process may never gain `finished`)
and, for a teammate, in the last `TEAMMATE_IDLE` seconds. The transcript is stat'ed before any
JSON is read, so a folder of old subagents costs one stat each.

Why not the others (findings on issue #65): `claude agents --json` carries no count, and the
screen's `← N agents` footer is not one (a session with no subagent shows `← 3 agents` too), and
reading every screen would cost a `claude logs` call per session.
"""

import json
import re
from pathlib import Path

from agent_sessions.claude.state import UUID

META_SUFFIX = ".meta.json"
TEAMMATE_IDLE = 300.0  # seconds: a teammate's transcript older than this is idle, not running
# Seconds: a background subagent whose transcript is older than this is not running, `finished` or
# not. Generous: a subagent mid-tool-call (a long build, a slow test run) writes nothing until
# the call returns, and counting a stuck one for a while is cheaper than hiding a live one.
RECENT = 1800.0
META_MAX_BYTES = 64 * 1024  # a meta is a few hundred bytes; anything far larger is not one
_NOT_ALNUM = re.compile(r"[^A-Za-z0-9]")


def project_dir_name(cwd: str) -> str:
    """Claude's folder name for `cwd` under `projects/`: every non-alphanumeric becomes `-`."""
    return _NOT_ALNUM.sub("-", cwd)


def subagents_dir(projects_dir: Path, session_id: str, cwd: str) -> Path | None:
    """The session's `subagents/` folder: under its cwd's project folder, else wherever it is.

    Claude shortens a very long folder name, so when the transcript is not where the cwd says,
    the search over every project is the fallback.
    """
    project = projects_dir / project_dir_name(cwd)
    direct = project / session_id / "subagents"
    if direct.is_dir():
        return direct
    if (project / f"{session_id}.jsonl").exists():
        return None  # its transcript is here, with no subagent yet
    return next(iter(sorted(projects_dir.glob(f"*/{session_id}/subagents"))), None)


def _running(meta: Path, *, since: float, now: float) -> bool:
    try:
        written = meta.with_name(meta.name.removesuffix(META_SUFFIX) + ".jsonl").stat().st_mtime
        if written < since or now - written > RECENT:
            return False  # before this process, or quiet too long: no JSON read at all
        if meta.stat().st_size > META_MAX_BYTES:
            return False
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False  # gone between the listing and the read, half-written or hostile: not running
    if not isinstance(data, dict) or data.get("finished") is True:
        return False
    if data.get("requestShape") != "background":
        return False
    teammate = isinstance(data.get("teamName"), str) and bool(data.get("teamName"))
    return not teammate or now - written <= TEAMMATE_IDLE


def count_running(directory: Path, *, since: float, now: float) -> int:
    """How many subagents in `directory` run now. An unreadable folder raises OSError."""
    return sum(
        _running(meta, since=since, now=now) for meta in sorted(directory.glob(f"*{META_SUFFIX}"))
    )


def running_agents(
    projects_dir: Path, session_id: str, cwd: str, started_at_ms: int | None, now: float
) -> int:
    """The background subagents session `session_id` runs now (0 with no `subagents/` folder).

    0 too for an id that is not a uuid (it is joined into a path and a glob) and for a session
    whose start is unknown: without it, a meta an earlier process left cannot be told apart.
    """
    if started_at_ms is None or not UUID.fullmatch(session_id):
        return 0
    directory = subagents_dir(projects_dir, session_id, cwd)
    if directory is None:
        return 0
    return count_running(directory, since=started_at_ms / 1000, now=now)
