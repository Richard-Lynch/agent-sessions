"""Claude's own background-session files, read-only: `~/.claude/jobs/<id>/state.json`, `pins.json`.

cc never writes here (Claude locks `pins.json`). `doctor` reads a session's saved `respawnFlags`
(what a bare `--resume` will use) and whether a keepalive id is pinned against the 8 h idle retire
(spec §5, §6). A file that cannot be parsed is reported as such, never as empty.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from agent_sessions.claude.small_json import JOB_LIMIT, read_small_json


@dataclass(frozen=True)
class JobState:
    """The parts of `state.json` cc reads."""

    job_id: str
    state: str
    detail: str
    session_id: str
    cwd: str
    respawn_flags: tuple[str, ...] = ()
    bridge_owner: str = ""  # bridgeOwnerAccountUuid: the account its Remote Control runs as
    respawn_flags_valid: bool = True
    worktree: str = ""  # worktreePath: the worktree claude made for it, and `claude rm` deletes

    @property
    def in_worktree(self) -> bool:
        """It runs in a worktree that dropping the job could delete."""
        return bool(self.worktree) or "/.claude/worktrees/" in f"{self.cwd}/"


@dataclass(frozen=True)
class JobsRead:
    status: str  # ok | not present | cannot read: …
    jobs: dict[str, JobState] = field(default_factory=dict)
    pins: tuple[str, ...] = ()


def jobs_dir(home: Path) -> Path:
    return home / ".claude" / "jobs"


def _str(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    return value if isinstance(value, str) else ""


def _job(path: Path) -> JobState | None:
    record = read_small_json(
        path, JOB_LIMIT
    )  # a pipe or hostile file is "unreadable", never a hang
    if not isinstance(record, dict):
        return None
    flags = record.get("respawnFlags")
    return JobState(
        job_id=path.parent.name,
        state=_str(record, "state"),
        detail=_str(record, "detail"),
        session_id=_str(record, "sessionId"),
        cwd=_str(record, "cwd"),
        bridge_owner=_str(record, "bridgeOwnerAccountUuid"),
        worktree=_str(record, "worktreePath"),
        respawn_flags_valid=isinstance(flags, list) and all(isinstance(f, str) for f in flags),
        respawn_flags=tuple(f for f in flags if isinstance(f, str))
        if isinstance(flags, list)
        else (),
    )


def read_jobs(home: Path) -> JobsRead:
    """Every job's state and the pin list, under `~/.claude/jobs`."""
    return read_jobs_dir(jobs_dir(home))


def read_jobs_dir(root: Path) -> JobsRead:
    """Every job's state and the pin list under one account's `jobs/` directory."""
    if not root.is_dir():
        return JobsRead(status="not present")
    jobs: dict[str, JobState] = {}
    broken: list[str] = []
    for state_file in sorted(root.glob("*/state.json")):
        job = _job(state_file)
        if job is None:
            broken.append(state_file.parent.name)
        else:
            jobs[job.job_id] = job
    pins: tuple[str, ...] = ()
    pins_file = root / "pins.json"
    if pins_file.exists():
        try:
            loaded = json.loads(pins_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return JobsRead(status=f"cannot read: {pins_file} is not JSON", jobs=jobs)
        if not isinstance(loaded, list):
            return JobsRead(status=f"cannot read: {pins_file} is not a list", jobs=jobs)
        pins = tuple(p for p in loaded if isinstance(p, str))
    status = "ok" if not broken else f"cannot read: state.json of {', '.join(broken)}"
    return JobsRead(status=status, jobs=jobs, pins=pins)
