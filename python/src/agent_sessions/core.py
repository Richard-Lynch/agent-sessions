"""The operations: every CLI command and MCP tool is a thin wrapper over a function here.

Each one takes a `Context` (the `claude` executable, the preferences, the paths) so tests can point
it at a fake `claude` and a scratch home, and returns data the wrappers print.
"""

import fcntl
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions.claude.argv import NewArgv
from agent_sessions.claude.debug_log import CONNECTED, Bridge, phone_link, read_bridge
from agent_sessions.claude.process import Claude, Output
from agent_sessions.claude.state import SHORT_ID, UUID, Session, State, parse_agents, sort_key
from agent_sessions.claude.trust import ensure_trusted
from agent_sessions.config import Config, Paths, expand, load_config
from agent_sessions.dirs import resolve_dir
from agent_sessions.errors import CcError, ClaudeFailedError, SourceUnreadableError

AGENTS_SOURCE = "claude agents --json"
# `claude --bg` prints `backgrounded · <id> · <name> (<status>)` first (after a possible
# `Starting background service…`), then hints such as `claude attach <id>` (spike, 2.1.311).
BACKGROUNDED_RE = re.compile(r"^backgrounded · (?P<id>[0-9a-f]{8}) ·", re.MULTILINE)
FIND_WAIT = 5.0  # seconds for the new record to appear in `claude agents --json`
NOT_APPLICABLE = "—"  # an em dash: the RC column for a session with no bridge to read


@dataclass(frozen=True)
class Context:
    """What every operation needs."""

    claude: Claude
    config: Config
    paths: Paths

    @classmethod
    def load(cls, home: Path | None = None) -> "Context":
        """The real thing: `claude` on PATH, `~/.config/cc/config.toml`, paths under `home`."""
        home = home or Path.home()
        config = load_config(home)
        return cls(claude=Claude.on_path(), config=config, paths=Paths.build(home, config))


# --- listing --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One session as `cc list` shows it."""

    session: Session
    rc: str
    where: str

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {}
        data.update(asdict(self.session))
        data["state"] = self.session.state.value
        data["rc"] = self.rc
        data["where"] = self.where
        return data


@dataclass(frozen=True)
class Listing:
    """What `cc list` found, and whether each source answered."""

    rows: tuple[Row, ...]
    sources: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {"sessions": [row.as_dict() for row in self.rows], "sources": dict(self.sources)}


def read_sessions(ctx: Context, *, include_all: bool) -> list[Session]:
    """Every record `claude agents --json [--all]` returns, parsed."""
    return parse_agents(ctx.claude.agents_json(include_all=include_all))


def _rc(ctx: Context, session: Session, now: float) -> str:
    if not (session.background and session.live):
        return NOT_APPLICABLE
    since = (session.started_at_ms or 0) / 1000
    bridge = read_bridge(ctx.paths.debug_log(session.id), since)
    return "?" if bridge is None else bridge.rc(now)


def _recent_enough(session: Session, now: float, days: int) -> bool:
    if session.live or session.started_at_ms is None:
        return True
    return now - session.started_at_ms / 1000 <= days * 86400


def list_sessions(ctx: Context, *, include_all: bool = False, now: float | None = None) -> Listing:
    """Spec §4.5: every session, sorted waiting → busy → idle → failed → stopped, then by recency.

    An unreadable source is reported in `sources` and the listing is empty; the CLI shows the
    reason, never a bare empty table.
    """
    now = time.time() if now is None else now
    try:
        sessions = read_sessions(ctx, include_all=include_all)
    except (SourceUnreadableError, ClaudeFailedError) as error:
        return Listing(rows=(), sources={AGENTS_SOURCE: f"cannot read: {error}"})
    days = ctx.config.list.show_stopped_days
    rows = tuple(
        Row(session=s, rc=_rc(ctx, s, now), where="background" if s.background else "external")
        for s in sorted(sessions, key=sort_key)
        if _recent_enough(s, now, days)
    )
    return Listing(rows=rows, sources={AGENTS_SOURCE: "ok"})


def age(started_at_ms: int | None, now: float) -> str:
    """`42s`, `5m`, `3h`, `9d`, or `?`."""
    if started_at_ms is None:
        return "?"
    seconds = max(0, int(now - started_at_ms / 1000))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def format_plain(listing: Listing, now: float | None = None) -> str:
    """The `--plain` table, followed by one line per source that is not `ok`."""
    now = time.time() if now is None else now
    header = ("NAME", "STATE", "RC", "WHERE", "REPO", "AGE", "ID")
    table = [
        (
            row.session.name or "(unnamed)",
            row.session.state.value,
            row.rc,
            row.where,
            Path(row.session.cwd).name or row.session.cwd or "?",
            age(row.session.started_at_ms, now),
            row.session.ref,
        )
        for row in listing.rows
    ]
    lines: list[str] = []
    if table:
        widths = [max(len(cells[i]) for cells in (header, *table)) for i in range(len(header))]
        lines.extend(
            "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()
            for cells in (header, *table)
        )
    elif all(status == "ok" for status in listing.sources.values()):
        lines.append("no sessions")
    lines.extend(f"({name}) {status}" for name, status in listing.sources.items() if status != "ok")
    return "\n".join(lines)


# --- naming a session -----------------------------------------------------------------------------


def resolve(ref: str, sessions: list[Session]) -> Session:
    """The one background session `ref` names: its short id, its conversation id, or its name.

    Raises:
        CcError: nothing matches, several live sessions share the name, or it is an interactive
            session cc cannot attach to (that is `adopt`, spec §4.2).
    """
    background = [s for s in sessions if s.background]
    by_id = [s for s in background if ref in {s.id, s.session_id}]
    if by_id:
        return by_id[0]
    by_name = [s for s in background if s.name == ref]
    if len(by_name) == 1:
        return by_name[0]
    if by_name:
        ids = ", ".join(s.ref for s in by_name)
        msg = f"{ref!r} names {len(by_name)} sessions ({ids}); use the id"
        raise CcError(msg)
    if any(s.name == ref for s in sessions):
        msg = f"{ref!r} is an interactive session outside cc; attach where it runs (no adopt yet)"
        raise CcError(msg)
    if SHORT_ID.match(ref) or UUID.match(ref):
        msg = f"no session {ref}"
    else:
        msg = f"no session named {ref!r}"
    raise CcError(msg)


def attach_argv(ctx: Context, ref: str) -> list[str]:
    """What the CLI execs for `cc attach <id|name>`: `claude attach <id>`, from live state."""
    session = resolve(ref, read_sessions(ctx, include_all=False))
    return ctx.claude.attach_argv(session.id)


def stop_session(ctx: Context, ref: str) -> Session:
    """`claude stop <id>`: the conversation is kept. Returns the session it stopped."""
    session = resolve(ref, read_sessions(ctx, include_all=False))
    ctx.claude.stop(session.id)
    return session


def completion_names(incomplete: str, load: Callable[[], Context] = Context.load) -> list[str]:
    """Live session names and ids for shell completion (spec §4.5: live state only, never files).

    Completion cannot report an error, so anything unreadable completes to nothing.
    """
    try:
        sessions = read_sessions(load(), include_all=False)
    except CcError:
        return []
    words = [w for s in sessions if s.background and s.live for w in (s.name, s.id) if w]
    return [w for w in dict.fromkeys(words) if w.startswith(incomplete)]


# --- new ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pacing:
    """How long `new` waits for evidence, and how (tests pass a fake sleep and tiny waits)."""

    rc_wait: float | None = None  # None: `[new] rc_wait` from config
    find_wait: float = FIND_WAIT
    poll: float = 1.0
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class NewRequest:
    """`cc new`'s inputs after the CLI parsed them. `None` means "the config decides"."""

    dir: str | None = None
    prompt: str = ""
    name: str = ""
    detach: bool = False
    create_dir: bool = False
    permission: str | None = None
    model: str | None = None
    agent: str | None = None
    effort: str | None = None
    worktree: str = ""
    trust: bool = True
    extra: tuple[str, ...] = ()


@dataclass(frozen=True)
class NewResult:
    """What `cc new` reports (spec §4.3): started, RC pending or RC connected, with the evidence."""

    session: Session
    work_dir: Path
    debug_log: Path
    outcome: str  # "started" | "RC pending" | "RC connected"
    link: str | None
    notes: tuple[str, ...]
    attach: list[str] | None  # argv to exec next, unless detached


def default_name(work_dir: Path, now: datetime | None = None) -> str:
    """`<dir>-<HHMM>`, local time."""
    now = now or datetime.now(tz=UTC).astimezone()
    return f"{work_dir.name or 'session'}-{now:%H%M}"


def unique_name(base: str, taken: set[str]) -> str:
    """`base`, else `base-2`, `base-3`… past the names live sessions already use."""
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def _record_started(paths: Paths, session: Session) -> None:
    """Append to `started.json`: MCP `stop_session` may only stop what cc started (spec §5)."""
    file = paths.started_file
    file.parent.mkdir(parents=True, exist_ok=True)
    # Concurrent `cc new`s append too: lock the read-modify-write and publish with a rename, so
    # a reader never sees a truncated file and no entry is lost.
    with file.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        entries: list[object] = []
        if file.exists():
            try:
                loaded = json.loads(file.read_text(encoding="utf-8"))
            except ValueError:
                loaded = []
            entries = loaded if isinstance(loaded, list) else []
        entries.append(
            {
                "id": session.id,
                "session_id": session.session_id,
                "name": session.name,
                "cwd": session.cwd,
                "started": datetime.now(tz=UTC).isoformat(timespec="seconds"),
            }
        )
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
        tmp.replace(file)


def _settle_debug_log(pending: Path, final: Path) -> None:
    """Give the debug file its id-keyed name, keeping the path claude saved pointing at it.

    The id is only known after `--bg` returns, so the session was started with `pending`. Renaming
    keeps the open file (claude's fd follows the inode); the symlink left behind keeps the saved
    `--debug-file` option valid, so a bare `--resume` keeps writing into `<id>.debug.log`.
    """
    final.parent.mkdir(parents=True, exist_ok=True)
    if pending.exists() and not pending.is_symlink():
        pending.rename(final)
    else:
        final.touch()
        pending.unlink(missing_ok=True)
    pending.symlink_to(final.name)


def _find_started(ctx: Context, output: Output, name: str, pacing: Pacing) -> Session:
    """The record of the session `--bg` just started, by the id it printed or by name."""
    match = BACKGROUNDED_RE.search(output.stdout)
    short_id = match["id"] if match else None
    deadline = time.monotonic() + pacing.find_wait
    while True:
        for s in read_sessions(ctx, include_all=True):
            # By the id claude printed; the name (unique among live sessions before the start)
            # only when none was printed, so a concurrent launch's record is never taken.
            matched = s.id == short_id if short_id else (s.name == name and s.live)
            if s.background and matched:
                if s.state in {State.FAILED, State.DEAD, State.STOPPED}:
                    tail = ctx.claude.run("logs", s.id, timeout=10.0).stdout.strip()[-1500:]
                    msg = f"session {s.id} ({name}) is {s.state.value} right after starting\n{tail}"
                    raise CcError(msg)
                return s
        if time.monotonic() >= deadline:
            break
        pacing.sleep(pacing.poll)
    printed = output.stdout.strip() or "(nothing)"
    who = short_id or repr(name)
    msg = f"`claude --bg` exited 0 but no session {who} appeared; it printed: {printed}"
    raise CcError(msg)


def _wait_for_rc(
    ctx: Context, session: Session, debug_log: Path, since: float, pacing: Pacing
) -> tuple[str, str | None, list[str]]:
    """Spec §4.3: `RC connected` needs a `state=connected` line AND the link in `claude logs`."""
    notes: list[str] = []
    link: str | None = None
    bridge: Bridge | None = None
    wait = ctx.config.new.rc_wait if pacing.rc_wait is None else pacing.rc_wait
    deadline = time.monotonic() + wait
    while True:
        bridge = read_bridge(debug_log, since)
        try:
            link = link or phone_link(ctx.claude.logs(session.id))
        except (ClaudeFailedError, SourceUnreadableError) as error:
            notes.append(f"claude logs: {error}")
            break
        if bridge is not None and bridge.state == CONNECTED and link:
            return "RC connected", link, notes
        if time.monotonic() >= deadline:
            break
        pacing.sleep(pacing.poll)
    if bridge is not None and bridge.state == CONNECTED:
        notes.append("bridge connected, no link in `claude logs` yet")
    elif bridge is not None and bridge.connected:
        notes.append(f"bridge connected then went {bridge.state}; not reporting connected")
    elif link:
        notes.append("link printed, no `state=connected` in the debug log yet")
    return "RC pending", link, notes


def new_session(ctx: Context, request: NewRequest, pacing: Pacing = Pacing()) -> NewResult:
    """Start a background session (`claude --bg --remote-control --name …`) and say how it went.

    Raises:
        CcError: a refused argument, an untrusted directory, or claude failing to start it.
    """
    cfg = ctx.config.new
    target = request.dir or (cfg.detached_default_dir if request.detach else ".")
    work_dir, notes = resolve_dir(
        target, expand(cfg.code_dir, ctx.paths.home), create=request.create_dir
    )
    trust_note = ensure_trusted(work_dir, ctx.paths, approve_now=request.trust)
    if trust_note:
        notes.append(trust_note)
    live = read_sessions(ctx, include_all=False)
    name = unique_name(request.name or default_name(work_dir), {s.name for s in live if s.live})
    pending = ctx.paths.log_dir / f"pending-{secrets.token_hex(6)}.debug.log"
    pending.parent.mkdir(parents=True, exist_ok=True)
    argv = NewArgv(
        name=name,
        permission=cfg.permission if request.permission is None else request.permission,
        debug_file=pending,
        model=cfg.model if request.model is None else request.model,
        agent=cfg.agent if request.agent is None else request.agent,
        effort=cfg.effort if request.effort is None else request.effort,
        worktree=request.worktree,
        prompt=request.prompt,
        extra=request.extra,
    ).build()
    since = time.time()
    output = ctx.claude.start_background(argv, work_dir)
    session = _find_started(ctx, output, name, pacing)
    debug_log = ctx.paths.debug_log(session.id)
    _settle_debug_log(pending, debug_log)
    _record_started(ctx.paths, session)
    outcome, link, rc_notes = _wait_for_rc(ctx, session, debug_log, since, pacing)
    return NewResult(
        session=session,
        work_dir=work_dir,
        debug_log=debug_log,
        outcome=outcome,
        link=link,
        notes=tuple(notes + rc_notes),
        attach=None if request.detach else ctx.claude.attach_argv(session.id),
    )
