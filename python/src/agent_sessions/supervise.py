"""`ccs supervise`: keep every `[[keepalive]]` session alive and reachable (spec §5).

The decision is a pure function of an observation and a memory (`decide`), ported from the
launcher watchdog with its timings unchanged; the side effects go through `agent_sessions.core`.
The heal ladder, one step per tick, re-checking identity and the pause flag before each step:

1. not busy, nothing attached      -> `claude respawn <id>` (same conversation, RC reconnects)
2. busy                            -> wait, up to BUSY_CAP
3. attached                        -> never respawn; type `/remote-control` through the send gate
                                      (only into a recognised, EMPTY, idle prompt), else wait
4. still unhealthy HEAL_GRACE after a step -> escalate; after two failed respawns, restart per
                                      the entry's mode (`resume` keeps the conversation)

Backstop: an entry whose session is stopped, retired or dead is resumed (bare `--resume`), with the
restart backoff. The supervisor never keeps the Mac awake.

Every tick it also records the ccs tmux server's pid and start time (`supervise-state.json`, key
`tmux`): when the server is gone or replaced, one line in `supervise.log` says when, the old and new
pid and start, and which sessions were lost, even with no keepalive entry affected (https://github.com/Richard-Lynch/agent-sessions/issues/214).

Every tick it also watches the OTHER sessions (#72): one that has sat at a prompt (`waiting`) for
longer than `[supervise] waiting_alert` minutes gets a macOS notification, repeated on a backoff
(`waiting_repeat`) while it stays unanswered.

Last in a tick, when the config has a `[[webhook]]` entry, it hands the session listing to
`agent_sessions.webhooks` (https://github.com/Richard-Lynch/agent-sessions/issues/278): the
deliveries run on that module's threads, never on this loop.
"""

import json
import re
import socket
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent_sessions import core, keepalive, recovery, webhooks
from agent_sessions import sessions as session_records
from agent_sessions.claude import tmux
from agent_sessions.claude.debug_log import (
    HEARTBEAT_STALE,
    TORN_DOWN,
    Bridge,
    follow_rotation,
    read_bridge,
)
from agent_sessions.claude.state import Session, State
from agent_sessions.config import Keepalive
from agent_sessions.crew import auditlog, escalation, mailbox
from agent_sessions.errors import AttachUnknownError, CcError, StartUnknownError

type Notifier = Callable[[str, str], None]

TICK = 15.0
STARTUP_GRACE = 60.0  # the bridge needs a few seconds to come up after a (re)start
WAKE_GRACE = 90.0  # after sleep the bridge reconnects by itself; give it room
HEAL_GRACE = 45.0  # time for a step to take before escalating
BUSY_CAP = 600.0  # do not interrupt a turn, but do not wait forever either
BACKOFF_BASE = 30.0
BACKOFF_MAX = 900.0
RESPAWN_ATTEMPTS = 2  # failed respawns before a restart
ONLINE_HOST = ("api.anthropic.com", 443)

TMUX_KEY = "\0tmux"  # `_last_line`'s key for the server watch: no keepalive key holds a NUL
LOST_KEY = "\0lost"  # the same for the lost-sessions watch
HOOKS_KEY = "\0webhooks"  # the same for the webhook pass
OK = "ok"
WAIT = "wait"
RESPAWN = "respawn"
TYPE_RC = "type_rc"
RESTART = "restart"
RESUME = "resume"
PAUSED_MEANWHILE = "paused while waiting for the lock; nothing done"
NOTIFY_TITLE_MAX = 60
NOTIFY_TEXT_MAX = 120
NOTIFY_TIMEOUT = 10.0
NOTIFY_RETRY = 60.0  # seconds before an alert that could not be shown is tried again
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
# The text travels as the run handler's arguments, never spliced into the script's source.
_NOTIFY_SCRIPT = (
    "on run argv",
    "display notification (item 2 of argv) with title (item 1 of argv)",
    "end run",
)


@dataclass
class Observation:
    """What one tick saw for one entry."""

    now: float
    alive: bool
    online: bool
    busy: bool
    attached: bool
    bridge: Bridge | None


@dataclass
class Memory:
    """What the supervisor remembers about one entry between ticks."""

    started_at: float = 0.0
    woke_at: float = 0.0
    healed_at: float = 0.0  # when the last ladder step was taken; 0 = none this episode
    unhealthy_since: float = 0.0
    respawns: int = 0  # ladder steps taken this episode
    restarts: int = 0  # consecutive restarts/resumes without a healthy check in between
    next_restart_at: float = 0.0
    last_ok_at: float = 0.0


def bridge_problem(obs: Observation) -> str | None:
    """Why the bridge is unhealthy, or None."""
    bridge = obs.bridge
    if bridge is None:
        return "no debug log for this generation"
    if bridge.state == TORN_DOWN:
        return "bridge torn down"
    if bridge.state != "connected":
        return f"bridge state is {bridge.state or 'unknown'}"
    if bridge.heartbeat is None or obs.now - bridge.heartbeat > HEARTBEAT_STALE:
        age = "never" if bridge.heartbeat is None else f"{obs.now - bridge.heartbeat:.0f}s ago"
        return f"last bridge heartbeat {age}"
    return None


def decide(obs: Observation, mem: Memory) -> tuple[str, str]:
    """(action, reason): one of ok, wait, respawn, type_rc, restart, resume."""
    if not obs.alive:
        if obs.now < mem.next_restart_at:
            return WAIT, f"not running; backing off {mem.next_restart_at - obs.now:.0f}s"
        return RESUME, "not running"
    problem = bridge_problem(obs)
    if problem is None:
        return OK, "connected"
    return _decide_unhealthy(obs, mem, problem)


def _grace(obs: Observation, mem: Memory) -> str | None:
    """Why the supervisor waits instead of acting on an unhealthy bridge, or None."""
    now = obs.now
    if not obs.online:
        return "the network is down"
    for since, grace, why in (
        (mem.started_at, STARTUP_GRACE, "just started"),
        (mem.woke_at, WAKE_GRACE, "just woke from sleep"),
        (mem.healed_at, HEAL_GRACE, "heal in progress"),
    ):
        if since and now - since < grace:
            return why
    if obs.busy and mem.unhealthy_since and now - mem.unhealthy_since < BUSY_CAP:
        return "mid-turn"
    if mem.respawns >= RESPAWN_ATTEMPTS and now < mem.next_restart_at:
        return f"respawns failed, backing off {mem.next_restart_at - now:.0f}s"
    return None


def _decide_unhealthy(obs: Observation, mem: Memory, problem: str) -> tuple[str, str]:
    why_wait = _grace(obs, mem)
    if why_wait is not None:
        return WAIT, f"{problem}; {why_wait}"
    if obs.attached:  # never a respawn or a restart under someone's terminal (spec §5 rung 3)
        return TYPE_RC, f"{problem}; a terminal is attached, so no respawn"
    if mem.respawns >= RESPAWN_ATTEMPTS:
        return RESTART, f"{problem}; {mem.respawns} respawns did not fix it"
    return RESPAWN, problem


@dataclass
class Stall:
    """A session seen at a prompt: since when (the first tick that saw it) and how often told.

    `alerts` counts alerts that were shown, and `last_alert` is when the last one was. `last_alert`
    is 0 when unknown (a state file from before repeats): the repeat clock then starts at the next
    tick, so an upgrade neither repeats at once nor forgets the stall. `retry_at` holds back a
    new attempt after one that failed.
    """

    since: float
    account: str = ""
    alerts: int = 0
    last_alert: float = 0.0
    retry_at: float = 0.0


def _noted(text: str, result: core.NewResult) -> str:
    """`text`, then the notes of the start it describes: a failure after the start is only one."""
    return "; ".join([text, *result.notes])


def clean(text: str, limit: int) -> str:
    """One line of plain text, at most `limit` characters.

    Control characters become spaces, and leading dashes go, so the text never reads as an option.
    """
    flat = " ".join(_CONTROL.sub(" ", text).split()).lstrip("- ")
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def notify_argv(title: str, message: str) -> list[str]:
    """`osascript`'s argv for one notification; the text is data, not AppleScript.

    The text comes from a session's screen, so it is passed after `--` to the run handler's
    `argv`: never parsed as an option (`-e …`), never spliced into the script's source.
    """
    script = [arg for line in _NOTIFY_SCRIPT for arg in ("-e", line)]
    data = [clean(title, NOTIFY_TITLE_MAX), clean(message, NOTIFY_TEXT_MAX)]
    return ["osascript", *script, "--", *data]


def notify_macos(title: str, message: str) -> None:
    """Show a macOS notification (no shell). Raises OSError or SubprocessError when it cannot."""
    subprocess.run(
        notify_argv(title, message), check=True, capture_output=True, timeout=NOTIFY_TIMEOUT
    )


def prompt_summary(rows: tuple[str, ...], kind: str) -> str:
    """The prompt's first line, and the line under it (a permission prompt's subject)."""
    lines = [line.strip() for line in escalation.request_text(rows, kind).splitlines()]
    return ": ".join([line for line in lines if line][:2])


STATE_TIME_MAX = 1e15  # seconds: far beyond any real clock, short of arithmetic trouble
STATE_ALERTS_MAX = 10**9


def _time(value: object, *, positive: bool = False) -> float | None:
    """A time from the state file as a float; None unless it is a sane number (never raises)."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)  # a huge int raises OverflowError here
    except OverflowError:
        return None
    if not (seconds > 0 if positive else seconds >= 0) or seconds > STATE_TIME_MAX:
        return None  # also rejects NaN and infinity
    return seconds


def waited_text(seconds: float) -> str:
    """`5 min`, `1 h 05 min`: how long a session has been waiting."""
    hours, minutes = divmod(int(seconds // 60), 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def read_stalls(path: Path) -> dict[str, Stall]:
    """The stalls a previous supervisor recorded in its state file.

    Nothing in the file may stop the supervisor starting: an unreadable file has no stalls, and an
    entry that is not sane (a wrong type, a time that is not a plausible number) is dropped alone.
    """
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # deep nesting, or over-long digit strings
        return {}
    raw = data.get("waiting") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    stalls: dict[str, Stall] = {}
    for key, item in raw.items():
        if isinstance(key, str) and isinstance(item, dict):
            stall = _read_stall(item)
            if stall is not None:
                stalls[key] = stall
    return stalls


def _read_stall(item: dict[str, object]) -> Stall | None:
    account, alerts = item.get("account", ""), item.get("alerts")
    if alerts is None and isinstance(item.get("alerted"), bool):
        alerts = 1 if item["alerted"] else 0  # written before repeats
    since = _time(item.get("since"), positive=True)
    last, retry = _time(item.get("last_alert", 0)), _time(item.get("retry_at", 0))
    if not isinstance(account, str) or not isinstance(alerts, int) or isinstance(alerts, bool):
        return None
    if not 0 <= alerts <= STATE_ALERTS_MAX:
        return None
    if since is None or last is None or retry is None:
        return None
    return Stall(since, account, alerts, last, retry)


@dataclass
class TmuxSeen:
    """The agents server as the last tick saw it, and what ran in it (tmux name -> label)."""

    pid: int
    started: int  # epoch seconds
    sessions: dict[str, str] = field(default_factory=dict)
    gone: bool = False  # the server stopped answering and has not come back


def read_tmux_seen(path: Path) -> TmuxSeen | None:
    """The server a previous supervisor saw, from its state file; None when it recorded none."""
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get("tmux") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return None
    pid, started, names, gone = (
        raw.get("pid"),
        raw.get("started"),
        raw.get("sessions"),
        raw.get("gone"),
    )
    if not (isinstance(pid, int) and isinstance(started, int) and isinstance(names, dict)):
        return None
    labels = {k: v for k, v in names.items() if isinstance(k, str) and isinstance(v, str)}
    return TmuxSeen(pid, started, labels, gone is True)


def _marked_back(label: str) -> str:
    """`alerting (5eb64408)` -> `alerting (5eb64408, back)`: running again in the new server."""
    return f"{label[:-1]}, back)" if label.endswith(")") else f"{label} (back)"


def _stamp(pid: int, started: int) -> str:
    return f"pid {pid} (up since {datetime.fromtimestamp(started, tz=UTC):%Y-%m-%dT%H:%M:%SZ})"


def is_online(timeout: float = 5.0) -> bool:
    """Can the bridge's host be reached at all? Any TCP answer counts."""
    try:
        with socket.create_connection(ONLINE_HOST, timeout=timeout):
            return True
    except OSError:
        return False


def _extra_of(session: Session, bound: Session) -> bool:
    """Whether `session` is still an unbound live copy of `bound` (the stop's re-check)."""
    return (
        session.background
        and session.live
        and session.id != bound.id
        and session.account == bound.account
        and bool(bound.name)
        and session.name == bound.name
        and session.cwd == bound.cwd
    )


def backoff(restarts: int) -> float:
    return min(BACKOFF_MAX, BACKOFF_BASE * 2 ** max(0, restarts - 1))


@dataclass
class Supervisor:
    """The loop's state over every entry, and its side effects (all through core)."""

    ctx: core.Context
    memories: dict[str, Memory] = field(default_factory=dict)
    online: Callable[[], bool] = is_online
    pacing: core.Pacing = field(default_factory=core.Pacing)
    log_lines: list[str] = field(default_factory=list)
    stalls: dict[str, Stall] = field(default_factory=dict)  # by conversation id
    tmux_seen: TmuxSeen | None = None  # the agents server at the last tick
    tmux_info: Callable[[], tmux.ServerInfo | None] | None = None  # None: ask the real server
    notifier: Notifier | None = None  # None: `notify_macos`, looked up when a stall is told
    hooks: webhooks.Hub | None = None  # None: no `[[webhook]]` entry, so nothing is ever sent
    _last_line: dict[str, str] = field(default_factory=dict)
    _lost_retry: float = 0.0  # when to try the lost-sessions notification again; 0: it never failed
    _wall: float = field(default_factory=time.time)
    _mono: float = field(default_factory=time.monotonic)

    # --- logging ---------------------------------------------------------------------------------

    def log(self, message: str) -> None:
        line = f"{datetime.now(tz=UTC):%Y-%m-%dT%H:%M:%SZ} {message}"
        self.log_lines.append(line)
        path = self.ctx.paths.log_dir / "supervise.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as out:
            out.write(line + "\n")

    def write_state(self, now: float, decisions: dict[str, tuple[str, str]]) -> None:
        path = self.ctx.paths.log_dir / "supervise-state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "at": now,
            "decisions": {k: {"action": a, "reason": r} for k, (a, r) in decisions.items()},
            "memory": {k: asdict(m) for k, m in self.memories.items()},
            # `alerted` stays so a supervisor from before repeats still reads (and suppresses) them
            "waiting": {k: {**asdict(s), "alerted": s.alerts > 0} for k, s in self.stalls.items()},
            "tmux": asdict(self.tmux_seen) if self.tmux_seen else None,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)

    # --- observing -------------------------------------------------------------------------------

    def memory(self, key: str) -> Memory:
        return self.memories.setdefault(key, Memory())

    def account_of(self, entry: Keepalive) -> str:
        """The account tag the entry's sessions carry ("" with no `[accounts]`)."""
        account = core.keepalive_account(self.ctx, entry)
        return account.name if account else ""

    def session_of(self, entry: Keepalive, sessions: list[Session]) -> Session | None:
        """The entry's live session by its binding, binding it first when it never was.

        An unbound entry is bound to the live session of its configured name once (the migration
        case); afterwards only the id counts. Only sessions on the entry's account count.
        """
        mine = self.account_of(entry)
        sessions = [s for s in sessions if s.account == mine]
        bindings = keepalive.read_bindings(self.ctx.paths)
        binding = bindings.get(entry.key)
        if binding is not None:
            matches = [
                s
                for s in sessions
                if s.background and (s.session_id == binding.session_id or s.id == binding.id)
            ]
            live = [s for s in matches if s.live]
            return live[0] if live else (matches[0] if matches else None)
        candidates = [s for s in sessions if s.background and s.live and s.name == entry.name]
        if len(candidates) == 1:
            keepalive.bind(self.ctx.paths, entry.key, candidates[0])
            self.log(
                f"{entry.key}: bound to {candidates[0].id} (live session named {entry.name!r})"
            )
            return candidates[0]
        return None

    def stop_extras(self, entry: Keepalive, bound: Session, sessions: list[Session]) -> None:
        """Stop live copies of the entry's session: same account, name and folder, not bound.

        A resume that came back under a new id used to be left running unbound, one per restart
        (#35). Only the bound session is the entry's; a same-named twin in the same folder is not
        something anyone else starts, as names are unique among live sessions.
        """
        for s in sessions:
            if (
                s.background
                and s.live
                and s.id != bound.id
                and s.account == bound.account
                and bound.name
                and s.name == bound.name
                and s.cwd == bound.cwd
            ):
                try:
                    core.stop_session(
                        self.ctx,
                        s.id,
                        found=core.Chosen(s, lambda fresh, bound=bound: _extra_of(fresh, bound)),
                    )
                    self.log(f"{entry.key}: stopped {s.id}, an unbound copy of {bound.id}")
                except CcError as error:
                    self.log(f"{entry.key}: could not stop {s.id}, a copy of {bound.id}: {error}")

    def foreign_binding(self, entry: Keepalive, sessions: list[Session]) -> str | None:
        """A problem when the entry's bound session is seen on another account (never acted on)."""
        if not self.ctx.multi:
            return None
        binding = keepalive.read_bindings(self.ctx.paths).get(entry.key)
        if binding is None:
            return None
        mine = self.account_of(entry)
        elsewhere = sorted(
            {
                s.account
                for s in sessions
                if s.background
                and s.account != mine
                and (s.session_id == binding.session_id or s.id == binding.id)
            }
        )
        if not elsewhere:
            return None
        return f"problem: bound session {binding.id} is on {', '.join(elsewhere)}, not {mine}"

    def observe(self, entry: Keepalive, session: Session | None, now: float) -> Observation:
        if session is None or not session.live:
            return Observation(
                now, alive=False, online=True, busy=False, attached=False, bridge=None
            )
        since = (session.started_at_ms or 0) / 1000
        for name in follow_rotation(self.ctx.paths.log_dir):
            self.log(f"{entry.key}: re-linked {name} after claude rotated it")
        log_path = core.debug_log_of(self.ctx.paths, session)
        if not log_path.exists() and entry.debug_file:
            log_path = Path(entry.debug_file).expanduser()
        bridge = read_bridge(log_path, since)
        obs = Observation(now, alive=True, online=True, busy=False, attached=False, bridge=bridge)
        if bridge_problem(obs):
            obs.online = self.online()
            obs.busy = session.state is State.BUSY
            try:
                obs.attached = bool(core.attached_clients(session))
            except AttachUnknownError as error:  # unknown is the safe side: no respawn (#78)
                self.log(f"{entry.key}: {error.__cause__}; treated as attached")
                obs.attached = True
        return obs

    # --- acting ----------------------------------------------------------------------------------

    def act(self, entry: Keepalive, session: Session | None, action: str, now: float) -> str:
        """Perform one ladder step under the session's lock; returns a note for the log."""
        mem = self.memory(entry.key)
        if action == RESUME:
            mem.restarts += 1
            mem.next_restart_at = now + backoff(mem.restarts)
            binding = keepalive.read_bindings(self.ctx.paths).get(entry.key)
            # The conversation's lock (issue #13 §4); an unbound entry has none yet: its key's.
            with keepalive.session_lock(
                self.ctx.paths, binding.session_id if binding else entry.key
            ):
                if keepalive.is_paused(self.ctx.paths, entry.key):
                    return PAUSED_MEANWHILE
                return self._resume(entry, session, now)
        if session is None:
            return "no session to act on"
        with keepalive.session_lock(self.ctx.paths, session.session_id or session.id):
            if keepalive.is_paused(self.ctx.paths, entry.key):
                return PAUSED_MEANWHILE
            if action in {RESPAWN, TYPE_RC}:
                step = self._respawn if action == RESPAWN else self._type_rc
                return step(mem, session, now)
            return self._restart(entry, session, mem, now)

    def _restart(self, entry: Keepalive, session: Session, mem: Memory, now: float) -> str:
        """Stop, replace and rebind as ONE transaction under the caller's lifecycle lock.

        So no tick resumes the old conversation while the replacement is still starting.
        """
        # The replacement's account and folder are checked BEFORE the stop and before any counter
        # moves: a refusal leaves the session running with its ladder as it was (its respawns
        # stay counted, so the next pass waits for the back-off instead of respawning again).
        try:
            if entry.restart == "fresh":
                core.check_replacement_account(
                    self.ctx, session, self._fresh_request(entry, session)
                )
            else:
                core.check_session_account(self.ctx, session)
        except CcError:
            mem.next_restart_at = now + backoff(mem.restarts + 1)
            raise
        mem.restarts += 1
        mem.next_restart_at = now + backoff(mem.restarts)
        mem.respawns = 0
        mem.healed_at = 0.0
        account = self.ctx.account(session.account)
        core.stop_held(self.ctx, session.session_id, account, self.pacing)
        if entry.restart == "fresh":
            return self._fresh(entry, session)
        return self._resume(entry, session, now)

    def _respawn(self, mem: Memory, session: Session, now: float) -> str:
        mem.respawns += 1
        mem.healed_at = now
        core.check_session_account(self.ctx, session)
        self.ctx.claude_for(session.account).respawn(session.id)
        return f"respawned {session.id}"

    def _type_rc(self, mem: Memory, session: Session, now: float) -> str:
        mem.healed_at = now
        request = core.SendRequest(text="/remote-control", force=True)
        try:  # the caller holds the session's lock
            core.send_message_held(self.ctx, session, request, self.pacing)
        except CcError as error:
            return f"could not type /remote-control: {error}"
        return "typed /remote-control"

    def _resume(self, entry: Keepalive, session: Session | None, now: float) -> str:
        mem = self.memory(entry.key)
        binding = keepalive.read_bindings(self.ctx.paths).get(entry.key)
        if binding is None:
            return self._fresh(entry, session)
        try:
            # Always bg (issue #13 §6), under the lock `act` holds, on the entry's account.
            result = core.resume_held(
                self.ctx,
                binding.session_id,
                detach=True,
                pacing=self.pacing,
                account=self.account_of(entry) or None,
            )
        except StartUnknownError as error:  # not a failure: no retry before the grace has passed
            mem.next_restart_at = max(mem.next_restart_at, now + core.START_GRACE)
            return f"resume of {binding.session_id} could not be confirmed: {error}"
        except CcError as error:
            return f"resume of {binding.session_id} failed: {error}"
        if result.outcome == core.STARTING:  # resumed just now, or found starting: let it come up
            mem.next_restart_at = max(mem.next_restart_at, now + STARTUP_GRACE)
            keepalive.bind(self.ctx.paths, entry.key, result.session)
            return _noted(f"{result.session.id} is still starting; waiting for it", result)
        mem.started_at = now
        mem.healed_at = mem.unhealthy_since = 0.0
        mem.respawns = 0
        keepalive.bind(self.ctx.paths, entry.key, result.session)
        return _noted(f"resumed {result.session.id} ({result.outcome})", result)

    def _fresh_request(self, entry: Keepalive, session: Session | None) -> core.NewRequest:
        return core.NewRequest(
            dir=entry.dir,
            name=entry.name or (session.name if session else entry.key),
            detach=True,
            permission=entry.permission,
            agent=entry.agent or None,
            account=self.account_of(entry) or None,  # never the override, never a .cc.toml
            backend="bg",  # keepalive always runs on bg, whatever `[new] backend` says (#13 §6)
        )

    def _fresh(self, entry: Keepalive, session: Session | None) -> str:
        request = self._fresh_request(entry, session)
        try:
            result = core.new_session_held(self.ctx, request, self.pacing)
        except StartUnknownError as error:  # not a failure: no retry before the grace has passed
            mem = self.memory(entry.key)
            mem.next_restart_at = max(mem.next_restart_at, time.time() + core.START_GRACE)
            return f"fresh start could not be confirmed: {error}"
        except CcError as error:
            return f"fresh start failed: {error}"
        mem = self.memory(entry.key)
        mem.started_at = time.time()
        if not result.session.live:  # still starting: a resume now could start it twice
            mem.next_restart_at = max(mem.next_restart_at, mem.started_at + STARTUP_GRACE)
        mem.healed_at = mem.unhealthy_since = 0.0
        mem.respawns = 0
        keepalive.bind(self.ctx.paths, entry.key, result.session)
        return _noted(f"started {result.session.id} ({result.outcome})", result)

    # --- the tick --------------------------------------------------------------------------------

    def tick(self, now: float | None = None) -> dict[str, tuple[str, str]]:
        """One pass over every entry; returns each entry's (action, reason)."""
        now = time.time() if now is None else now
        now_mono = time.monotonic()
        asleep = (now - self._wall) - (now_mono - self._mono)
        if asleep > 2 * TICK:
            self.log(f"woke from ~{asleep:.0f}s of sleep")
            for mem in self.memories.values():
                mem.woke_at = now
        self._wall, self._mono = now, now_mono
        unreadable: dict[str, str] = {}
        try:
            if self.ctx.multi:
                # One account's broken listing must not stop the others' supervision.
                sessions, unreadable = core.read_sessions_tolerant(self.ctx, include_all=True)
            else:
                sessions = core.read_sessions(self.ctx, include_all=True)
        except CcError as error:
            self.log(f"cannot read sessions: {error}")
            self.watch_tmux([])
            self.write_state(now, {})
            return {}
        self.watch_tmux(sessions)
        self.watch_running(sessions, unreadable, now)
        decisions: dict[str, tuple[str, str]] = {}
        for entry in self.ctx.config.keepalive:
            mine = self.account_of(entry)
            if mine in unreadable:
                why = f"cannot read {mine}'s sessions ({unreadable[mine]})"
                decisions[entry.key] = self._record(entry.key, WAIT, why)
                continue
            foreign = self.foreign_binding(entry, sessions)
            if foreign is not None:
                decisions[entry.key] = self._record(entry.key, WAIT, foreign)
                continue
            decisions[entry.key] = self._tick_entry(entry, sessions, now)
        self._other_passes(sessions, now, unreadable)
        self.write_state(now, decisions)
        self.push(sessions, now)
        return decisions

    def push(self, sessions: list[Session], now: float) -> None:
        """Hand the listing to the webhook targets that are due one; never ends the tick."""
        if self.hooks is None:
            return
        try:
            self.hooks.tick(sessions, now)
        except webhooks.SURVIVED as error:
            line = f"webhooks: {error if isinstance(error, CcError) else type(error).__name__}"
            if self._last_line.get(HOOKS_KEY) != line:
                self.log(line)
            self._last_line[HOOKS_KEY] = line
        else:
            self._last_line.pop(HOOKS_KEY, None)

    def watch_tmux(self, sessions: list[Session]) -> None:
        """Log the agents server gone, or replaced by another process, and the sessions lost (https://github.com/Richard-Lynch/agent-sessions/issues/214).

        Runs every tick whatever the keepalive entries are. An unreadable server (it did not
        answer) is not "gone": it is told once and the last sighting is kept.
        """
        name = core.agents_server(self.ctx).name
        head = f"tmux server {name}"
        probe = self.tmux_info or core.agents_server(self.ctx).info
        try:
            info = probe()
        except CcError as error:
            line = f"{head}: {error}"
            if self._last_line.get(TMUX_KEY) != line:
                self.log(line)
            self._last_line[TMUX_KEY] = line
            return
        self._last_line.pop(TMUX_KEY, None)
        prev = self.tmux_seen
        if info is None:
            if prev is not None and not prev.gone:
                lost = ", ".join(prev.sessions.values()) or "none"
                self.log(f"{head}: {_stamp(prev.pid, prev.started)} gone; lost: {lost}")
                self.tmux_seen = TmuxSeen(prev.pid, prev.started, prev.sessions, gone=True)
            return
        labels = {n: self._tmux_label(n, sessions, prev) for n in info.sessions}
        now_seen = TmuxSeen(info.pid, info.started, labels)
        new = _stamp(info.pid, info.started)
        if prev is not None and prev.gone:
            self.log(f"{head}: {new} started; it was gone since {_stamp(prev.pid, prev.started)}")
        elif prev is not None and (prev.pid, prev.started) != (info.pid, info.started):
            # A new pid means every old session died, even one resumed into the new server since.
            lost = ", ".join(
                _marked_back(label) if n in labels else label for n, label in prev.sessions.items()
            )
            old = _stamp(prev.pid, prev.started)
            self.log(f"{head}: {old} replaced by {new}; lost: {lost or 'none'}")
        self.tmux_seen = now_seen

    def watch_running(
        self, sessions: list[Session], unreadable: dict[str, str], now: float
    ) -> None:
        """Write down what runs, and tell the owner once when a restart or a crash took sessions.

        Early in the tick: on a struggling Mac the rest can take minutes, and what is written here
        is all that is known after a crash.
        """
        try:
            book = recovery.look(self.ctx, sessions, unreadable=unreadable, now=now)
            self._last_line.pop(LOST_KEY, None)
            fresh = [
                x for x in book.lost.values() if not x.told and now - x.at >= recovery.TELL_AFTER
            ]
            if not fresh or now < self._lost_retry:
                return
            names = ", ".join(x.seen.name or x.seen.uuid for x in fresh)
            crew = sum(1 for x in fresh if x.seen.parent)
            title = (
                f"{len(fresh)} session{'s' if len(fresh) > 1 else ''} lost in a restart or a crash"
            )
            note = f" ({crew} of them crew workers)" if crew else ""
            try:
                (self.notifier or notify_macos)(title, f"`ccs restore` brings them back{note}")
            except (OSError, subprocess.SubprocessError) as error:
                if not self._lost_retry:
                    self.log(f"lost sessions: could not notify: {error}; retrying; lost: {names}")
                self._lost_retry = now + NOTIFY_RETRY
                return
            self._lost_retry = now + NOTIFY_RETRY  # if it cannot be written that they were told
            self.log(f"lost sessions: {names}; `ccs restore` brings them back")
            recovery.told(self.ctx, [x.seen.uuid for x in fresh])
            self._lost_retry = 0.0
        except CcError as error:
            line = f"lost sessions: {error}"
            if self._last_line.get(LOST_KEY) != line:
                self.log(line)
            self._last_line[LOST_KEY] = line

    @staticmethod
    def _tmux_label(name: str, sessions: list[Session], prev: TmuxSeen | None) -> str:
        """`name (id)` of the session running in tmux session `name`; the old label, else `name`."""
        for s in sessions:
            if s.session_id and tmux.session_name(s.session_id) == name:
                return f"{s.name} ({s.id})" if s.name else s.id
        return prev.sessions.get(name, name) if prev else name

    def _other_passes(
        self, sessions: list[Session], now: float, unreadable: dict[str, str]
    ) -> None:
        """Crew escalation and mail, then stalled prompts: one failing never stops the others."""
        with auditlog.scope(self.ctx):  # the audit log is read once for both
            try:
                escalation.tick(self.ctx, sessions, now, unreadable)
            except CcError as error:
                self.log(f"crew escalation: {error}")
            try:
                mailbox.retry(self.ctx, now)
            except CcError as error:
                self.log(f"crew mail: {error}")
        try:
            self.watch_waiting(sessions, now, unreadable)
        except CcError as error:
            self.log(f"waiting alert: {error}")

    def _tick_entry(self, entry: Keepalive, sessions: list[Session], now: float) -> tuple[str, str]:
        mem = self.memory(entry.key)
        if keepalive.is_paused(self.ctx.paths, entry.key):
            return self._record(entry.key, WAIT, "paused (cc keep off)")
        session = self.session_of(entry, sessions)
        if session is not None and session.live:
            self.stop_extras(entry, session, sessions)
        if session is not None and session.live and session.started_at_ms:
            mem.started_at = max(mem.started_at, session.started_at_ms / 1000)
        obs = self.observe(entry, session, now)
        # The unhealthy episode starts NOW, before deciding: the busy grace must cover the first
        # unhealthy tick too, or a mid-turn session is respawned at once.
        if obs.alive and bridge_problem(obs) is not None and not mem.unhealthy_since:
            mem.unhealthy_since = now
        action, reason = decide(obs, mem)
        if action == OK:
            mem.healed_at = mem.unhealthy_since = 0.0
            mem.respawns = 0
            mem.last_ok_at = now
            if now - mem.started_at > BUSY_CAP:
                mem.restarts = 0
        elif not mem.unhealthy_since:
            mem.unhealthy_since = now
        if action in {RESPAWN, TYPE_RC, RESTART, RESUME}:
            try:
                note = self.act(entry, session, action, now)
            except CcError as error:  # one entry's failure never ends the others' supervision
                note = f"FAILED: {error}"
            reason = f"{reason} -> {note}"
        return self._record(entry.key, action, reason)

    # --- sessions stuck at a prompt (#72) ---------------------------------------------------------

    def keepalive_ids(self, sessions: list[Session]) -> set[str]:
        """Every id (short and conversation) of a session a `[[keepalive]]` entry owns."""
        return keepalive.owned_ids(self.ctx.config.keepalive, self.ctx.paths, sessions)

    def watch_waiting(
        self, sessions: list[Session], now: float, unreadable: dict[str, str] | None = None
    ) -> None:
        """Notify a non-keepalive session `waiting` past the threshold, then repeat on a backoff.

        The first alert comes at `waiting_alert` minutes; each next one after the next gap of
        `waiting_repeat` (the last gap repeats), counted from the previous alert. One alert per
        session per pass, so a Mac that slept gets one on waking and then the schedule restarts.

        Crew children (a record with a `crew.parent`) are skipped: their parent handles them (#129).
        A stall is the session plus the tick that first saw it waiting; it ends when the session
        leaves `waiting`, so the next stall starts a new series. Stalls on an account whose listing
        could not be read are kept as they were.
        """
        minutes = self.ctx.config.supervise.waiting_alert
        if minutes <= 0:
            self.stalls = {}
            return
        owned = self.keepalive_ids(sessions)
        records = session_records.read(self.ctx.paths)
        stalls = {k: s for k, s in self.stalls.items() if s.account in (unreadable or {})}
        for session in sessions:
            key = session.session_id or session.id
            if session.state is not State.WAITING or key in owned or session.id in owned:
                continue
            record = records.get(key)
            if record and record.crew and record.crew.parent:
                continue  # a crew child: its parent is already escalated (#129)
            stall = self.stalls.get(key) or Stall(since=now, account=session.account)
            stalls[key] = stall
            try:
                self._watch_stall(session, stall, now, minutes)
            except (CcError, ArithmeticError, ValueError) as error:  # never stops the others
                self.log(f"waiting alert: {session.name or session.ref}: {error}")
        self.stalls = stalls

    def _watch_stall(self, session: Session, stall: Stall, now: float, minutes: int) -> None:
        # A clock moved back must not make a wait negative: the stall starts again from now.
        stall.since = min(stall.since, now)
        stall.last_alert = min(stall.last_alert, now)
        stall.retry_at = min(stall.retry_at, now + NOTIFY_RETRY)  # never further ahead than a retry
        if not self._alert_due(stall, now, minutes):
            return
        if self._alert(session, now - stall.since, first_failure=stall.retry_at == 0):
            stall.alerts += 1
            stall.last_alert = now
            stall.retry_at = 0.0
        else:
            stall.retry_at = now + NOTIFY_RETRY

    def _alert_due(self, stall: Stall, now: float, minutes: int) -> bool:
        if now < stall.retry_at:
            return False
        if stall.alerts == 0:
            return now - stall.since >= minutes * 60
        if stall.last_alert <= 0:  # unknown (written before repeats): start the repeat clock now
            stall.last_alert = now
            return False
        gaps = self.ctx.config.supervise.waiting_repeat
        return bool(gaps) and now - stall.last_alert >= gaps[min(stall.alerts, len(gaps)) - 1] * 60

    def _alert(self, session: Session, waited: float, *, first_failure: bool) -> bool:
        """Show one alert; False when it could not be shown (osascript failed or was missing).

        macOS itself may still drop a shown one (notifications off for osascript, a Focus mode):
        osascript exits 0 then, and ccs cannot tell.
        """
        label = session.name or session.ref
        try:
            peeked = core.peek_session(self.ctx, session)
            prompt = prompt_summary(peeked.rows, peeked.view.kind)
        except CcError as error:
            prompt = ""
            self.log(f"waiting alert: cannot peek {label}: {error}")
        suffix = f" ({waited_text(waited)})"  # always kept: only the prompt is shortened
        text = clean(prompt or "waiting at a prompt", NOTIFY_TEXT_MAX - len(suffix))
        message = text + suffix
        send = self.notifier or notify_macos
        try:
            send(f"{label} is waiting", message)
        except (OSError, subprocess.SubprocessError) as error:
            if first_failure:  # one line per run of failures, not one per retry
                self.log(f"waiting alert: could not notify for {label}: {error}; retrying")
            return False
        self.log(f"waiting alert: {label} ({session.ref}) has waited {waited:.0f}s: {message}")
        return True

    def _record(self, key: str, action: str, reason: str) -> tuple[str, str]:
        line = f"{key}: {action}: {reason}"
        head = line.split(";", maxsplit=1)[0]
        if action not in {WAIT, OK} or head != self._last_line.get(key, ""):
            self.log(line)
        self._last_line[key] = head
        return action, reason


def run(
    ctx: core.Context,
    *,
    once: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    tick: float = TICK,
    online: Callable[[], bool] = is_online,
) -> int:
    """The loop. A second instance exits 0 with a log line (spec §5, one supervisor)."""
    lock = keepalive.try_supervisor_lock(ctx.paths)
    supervisor = Supervisor(ctx, online=online)
    if lock is None:
        supervisor.log("another supervisor holds the lock; exiting")
        return 0
    # A restarted supervisor keeps the stalls it already told, so none is told twice.
    supervisor.stalls = read_stalls(ctx.paths.log_dir / "supervise-state.json")
    supervisor.tmux_seen = read_tmux_seen(ctx.paths.log_dir / "supervise-state.json")
    if ctx.config.webhooks:
        supervisor.hooks = webhooks.Hub(ctx, supervisor.log)
    try:
        supervisor.log(f"supervising {len(ctx.config.keepalive)} keepalive entries every {tick:g}s")
        if supervisor.hooks:
            targets = ", ".join(f"{t.name} ({t.origin})" for t in ctx.config.webhooks)
            supervisor.log(f"webhooks: posting the session listing to {targets}")
        core.refresh_names(ctx)
        while True:
            supervisor.tick()
            if once:
                if supervisor.hooks:  # one pass is the whole run: let its deliveries finish
                    supervisor.hooks.wait_idle(webhooks.ONCE_GRACE)
                return 0
            sleep(tick)
    finally:
        if supervisor.hooks:
            supervisor.hooks.close()
        lock.release()
