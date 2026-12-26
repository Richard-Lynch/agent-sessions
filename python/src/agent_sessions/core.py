"""The operations: every CLI command and MCP tool is a thin wrapper over a function here.

Each one takes a `Context` (the `claude` executable, the preferences, the paths) so tests can point
it at a fake `claude` and a scratch home, and returns data the wrappers print.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import time
import uuid as uuids
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

from agent_sessions import (
    __version__,
    accounts,
    aliases,
    claims,
    follow,
    keepalive,
    quota,
    registry,
    sessions,
    shared_box,
    start_guard,
    tab,
    usage,
    worktrees,
)
from agent_sessions.ages import age, age_seconds, format_age
from agent_sessions.claude import (
    attach_pty,
    folder,
    jobs,
    legacy_tmux,
    process_file,
    process_tree,
    screen,
    tmux,
    transcripts,
    view,
)
from agent_sessions.claude.argv import NewArgv, launch_options, permission_args
from agent_sessions.claude.debug_log import (
    CONNECTED,
    HEARTBEAT_STALE,
    Bridge,
    follow_rotation,
    read_bridge,
)
from agent_sessions.claude.process import (
    Claude,
    Output,
    ambient_env,
    clean_env,
    without_colour_choice,
)
from agent_sessions.claude.small_json import JOB_LIMIT, LOGIN_LIMIT, read_small_json
from agent_sessions.claude.state import (
    RECORD_KIND,
    SHORT_ID,
    SORT_ORDER,
    STARTING_MARK,
    TRANSCRIPT_KIND,
    UUID,
    Session,
    State,
    parse_agents,
    shown_state,
    sort_key,
)
from agent_sessions.claude.terminal_text import pasteable
from agent_sessions.claude.trust import ensure_trusted, grant, is_repo, is_trusted, trust_key
from agent_sessions.config import Account, Config, Keepalive, Paths, expand, load_config
from agent_sessions.crew import (
    approvals,
    brief,
    escalation,
    events,
    lineage,
    permissions,
    workspace,
)

if TYPE_CHECKING:
    from agent_sessions.crew.identity import Caller
from agent_sessions.dirs import resolve_dir
from agent_sessions.errors import (
    AttachUnknownError,
    CcError,
    ClaudeFailedError,
    NotConfirmedError,
    NotTypedError,
    SourceUnreadableError,
    StartUnknownError,
    UntrustedError,
)
from agent_sessions.start_outcome import Look, Outcome, decide

# `claude --bg` prints `backgrounded · <id> · <name> (<status>)` first (after a possible
# `Starting background service…`), then hints such as `claude attach <id>` (spike, 2.1.311).
AGENTS_SOURCE = registry.AGENTS_SOURCE
BACKGROUNDED_RE = re.compile(r"^backgrounded · (?P<id>[0-9a-f]{8}) ·", re.MULTILINE)
FIND_WAIT = 5.0  # seconds for the new record to appear in `claude agents --json`
# A new bg session can be listed long before its process is: 18 and 22 s on a Mac short of memory
# (https://github.com/code-is-magic/agent-sessions/issues/157). While claude has printed its id and
# not said it ended, the wait is this many times longer.
SLOW_START = 6
# How long after its start a background session with no process is taken to be starting, not dead.
START_GRACE = 120.0
STARTING = "starting"  # the outcome of a start whose process is still not listed after that
NOT_APPLICABLE = "—"  # an em dash: the RC column for a session with no bridge to read
SESSIONS_SOURCE = "sessions.json"
EXTERNAL = "ext"  # the BACKEND of a session running outside cc


@dataclass(frozen=True)
class Context:
    """What every operation needs."""

    claude: Claude
    config: Config
    paths: Paths
    tmux_dir: Path | None = None  # None: tmux's own socket directory for this uid
    # `ccs --account NAME COMMAND`: a SESSION names only this account's sessions ("": every one's).
    only: str = ""
    # False for a read that may be abandoned (`crew_wait`'s workers): a listing then leaves cc's
    # own records and the tmux labels alone, whoever finishes it.
    following: bool = True

    @classmethod
    def load(cls, home: Path | None = None, tmux_dir: Path | None = None) -> Context:
        """The real thing: `claude` on PATH, `~/.config/cc/config.toml`, paths under `home`."""
        home = home or Path.home()
        config = load_config(home)
        accounts.check_config(config, home)
        return cls(
            claude=Claude.on_path(),
            config=config,
            paths=Paths.build(home, config),
            tmux_dir=tmux_dir,
        )

    @property
    def multi(self) -> bool:
        """Multi-account mode (an `[accounts]` table)."""
        return accounts.multi(self.config)

    def account(self, name: str) -> Account | None:
        """The account a session tag names; `None` with no `[accounts]`."""
        return accounts.of_session(self.config, name)

    def claude_for(self, account: Account | str | None) -> Claude:
        """The `claude` whose children run as `account` (`self.claude` with no `[accounts]`)."""
        found = self.account(account) if isinstance(account, str) else account
        return accounts.claude_for(self.claude, self.config, found, self.paths.home)

    def paths_for(self, account: Account | None) -> Paths:
        """`paths`, with the account's global config file (where its trust is recorded)."""
        return accounts.paths_for(self.paths, self.config, account)

    def exec_env(self, account: Account | None) -> dict[str, str] | None:
        """The environment for an exec on `account`; `None` (exec unchanged) with no accounts."""
        return accounts.inherited_env(self.config, account, self.paths.home)

    def listers(self) -> tuple[registry.Lister, ...] | None:
        """One lister per account in multi-account mode; `None` (the default one) otherwise."""
        if self.config.accounts is None:
            return None
        return tuple(self.lister(a) for a in self.config.accounts.accounts)

    def lister(self, account: Account) -> registry.Lister:
        found = accounts.claude_paths(self.config, account, self.paths.home)
        return registry.Lister(
            account=account.name,
            claude=self.claude_for(account),
            projects_dir=found.projects,
            transcript_cache=accounts.transcript_cache(self.paths, account),
        )

    def read(
        self,
        *,
        include_all: bool = False,
        with_transcripts: bool | None = None,
        with_subagents: bool = True,
        reads: registry.Reading | None = None,
    ) -> registry.Registry:
        """Every source read once (spec §6).

        Actions that act on Claude's own state pass `with_subagents=False`; every listing and
        row keeps the default, so the count has one source.
        """
        try:
            records: dict[str, sessions.Record] | None = sessions.read(self.paths)
        except SourceUnreadableError:
            records = None  # `list` reports it as a source; the registry lists claude's rows
        return registry.read_registry(
            self.claude,
            self.paths,
            include_all=include_all,
            with_transcripts=with_transcripts,
            tmux_dir=self.tmux_dir,
            listers=self.listers(),
            agents=tmux.Server.named(self.config.tmux.socket, self.tmux_dir),
            records=records,
            home_account=self.config.accounts.home.name if self.config.accounts else "",
            with_subagents=with_subagents,
            follow=self.follow if reads is None or reads.claim_follow() else None,
            reads=reads,
        )

    def follow(self, found: list[Session]) -> dict[str, sessions.Record] | None:
        """The records, once each session in `found` that changed conversation has its own."""
        if not self.following:
            return None
        home = self.config.accounts.home.name if self.config.accounts else ""
        server = tmux.Server.named(self.config.tmux.socket, self.tmux_dir)
        return follow.follow(self.paths, server, found, home, self._title_of)

    def _title_of(self, session: Session) -> str:
        return _latest_name(self, session.session_id, session.cwd, self.account(session.account))


# --- listing --------------------------------------------------------------------------------------


# Claude's own status words on a Session: kept for `ccs list --json` and debugging, never shown to
# an agent (see Row.as_dict).
RAW_CLAUDE_FIELDS = ("status", "raw_state")


@dataclass(frozen=True)
class Row:
    """One session as every surface sees it: the table, the picker, `--json` and MCP (issue #59).

    Every fact a surface shows is a field here, computed once, when the row is made (the derived
    ones from `session` and `now`). The surfaces only format the fields, and `as_dict` is the one
    serializer, so no column can be missing from `--json` or MCP.
    """

    session: Session
    rc: str
    where: str
    last: str = ""
    multi: bool = False  # multi-account mode: the row carries its `account`
    # Where it runs when live (`bg`, `ext`), where `resume` starts it when stopped; `?` when
    # sessions.json cannot be read, "" for a transcript cc never managed.
    backend: str = ""
    managed: bool = False  # its uuid is in sessions.json (on its account)
    bg_id: str = ""  # its background job's short id, live or ended ("" for none)
    crew: dict[str, object] | None = None
    escalation: str = ""
    agents: int = 0  # background subagents running now (issue #65); 0 for none
    # From its transcript (issue #57): the agent's last reply with text, and the last message a
    # person typed or queued (`ccs send` too); ISO 8601, "" when unknown.
    last_agent_at: str = ""
    last_user_at: str = ""
    # When the sources were read; the ages are as of then (None: unknown). A field, not an
    # InitVar, so `replace(row, rc=...)` keeps it and never re-ages a row behind its caller's back.
    now: float | None = field(default=None, repr=False, compare=False)
    # Its `claude attach` clients, by pid (a live background session's; () for any other); None
    # when they could not be read.
    attached: tuple[registry.Client, ...] | None = ()
    # Why its account was chosen, as cc recorded it when it started the session (`cli`, `override`,
    # `repo`, `rule`, `default`, `pool:NAME+…`, `session`, `adopt`); None when no record has one.
    chosen_by: str | None = None
    repo: str = field(init=False)  # the REPO column: the folder's name, a worktree's repo's
    worktree: bool = field(init=False)  # it runs in a claude worktree (the card's `worktree`)
    age_s: int | None = field(init=False)  # seconds since it started (STARTED); None: unknown
    started_at: str = field(init=False)  # ISO 8601 (UTC) when it started, "" when unknown
    last_agent_s: int | None = field(init=False)  # seconds since `last_agent_at` (AGENT)
    last_user_s: int | None = field(init=False)  # seconds since `last_user_at` (USER)
    # The newest of `started_at`, `last_agent_at` and `last_user_at` (UPDATED): its last change
    # cc can date. "" when none is known.
    updated_at: str = field(init=False)
    updated_s: int | None = field(init=False)  # seconds since `updated_at` (UPDATED)
    # The STATE every surface shows: Claude's, except idle with subagents running is busy. The
    # send gate reads `session.state` instead, so such a session still takes queued input.
    state: State = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", shown_state(self.session.state, self.agents))
        cwd = self.session.cwd
        started = self.session.started_at_ms
        in_worktree = bool(cwd) and worktrees.claude_worktree_root(Path(cwd)) is not None
        object.__setattr__(self, "repo", worktrees.repo_label(cwd))
        object.__setattr__(self, "worktree", in_worktree)
        age = None
        if started is not None and self.now is not None:
            age = age_seconds(started, self.now)
        object.__setattr__(self, "age_s", age)
        object.__setattr__(self, "started_at", "" if started is None else iso_from_ms(started))
        agent_s = user_s = None
        if self.now is not None:
            agent_s = seconds_since(self.last_agent_at, self.now)
            user_s = seconds_since(self.last_user_at, self.now)
        object.__setattr__(self, "last_agent_s", agent_s)
        object.__setattr__(self, "last_user_s", user_s)
        updated = newest(self.started_at, self.last_agent_at, self.last_user_at)
        object.__setattr__(self, "updated_at", updated)
        updated_s = None if self.now is None else seconds_since(updated, self.now)
        object.__setattr__(self, "updated_s", updated_s)

    def as_dict(self, *, raw: bool = True) -> dict[str, object]:
        """The row as JSON. `raw=False` leaves out Claude's own `status` and `state` words.

        Claude's `state` does not mean what it says (an idle session waiting for its next message
        shows `blocked`, spec §6), so an agent reading it misreports a healthy session as stuck.
        The MCP tools give agents cc's normalised `state` only; `ccs list --json` keeps both.
        """
        data: dict[str, object] = {}
        data.update(asdict(self.session))
        if not self.multi:
            data.pop("account", None)
        else:
            data["chosen_by"] = self.chosen_by
        if not raw:
            for name in RAW_CLAUDE_FIELDS:
                data.pop(name, None)
        data["state"] = self.state.value
        data["agents"] = self.agents
        data["ref"] = self.session.ref
        data["rc"] = self.rc
        data["where"] = self.where
        data["last"] = self.last
        data["backend"] = self.backend or None
        data["managed"] = self.managed
        data["bg_id"] = self.bg_id or None
        if self.crew is not None:
            data["crew"] = self.crew
        if self.escalation:
            data["escalation"] = self.escalation
        data["repo"] = self.repo
        data["worktree"] = self.worktree
        data["age_s"] = self.age_s
        data["attached"] = None if self.attached is None else [asdict(c) for c in self.attached]
        data["started_at"] = self.started_at or None
        data["last_agent_at"] = self.last_agent_at or None
        data["last_agent_s"] = self.last_agent_s
        data["last_user_at"] = self.last_user_at or None
        data["last_user_s"] = self.last_user_s
        data["updated_at"] = self.updated_at or None
        data["updated_s"] = self.updated_s
        return data


# The top-level fields a per-session MCP result had in 0.10 (issue #59, decision 4): copies of
# `session.*`, deprecated, to be dropped in a later release (`account` only with `[accounts]`).
DEPRECATED_RESULT_FIELDS = ("id", "session_id", "name", "cwd", "account", "backend")


def session_result(row: Row, sources: dict[str, str]) -> dict[str, object]:
    """What a per-session result says about its session: its row, as MCP lists it, as `session`.

    `sources` is the re-read's status: every source that did not answer is listed, so a row
    read without one (an unknown placement, no backend) is never mistaken for a clean read.
    """
    data = row.as_dict(raw=False)
    copies = {name: data[name] for name in DEPRECATED_RESULT_FIELDS if name in data}
    copies["id"] = data["id"] or None  # as 0.10/0.11 gave it: null for a session with no job id
    unread = {name: status for name, status in sources.items() if status != "ok"}
    return {**copies, "session": data, "sources": unread}


NOBODY = "-"  # the ATTACHED cell of a session no terminal is attached to

# Phrases of the send gate's refusals that the crew mail retry sorts them by (how long to wait
# before asking again). The sentences are built from them, so rewording one moves both.
GATE_ATTACHED = "terminal is attached to"
GATE_KEEPALIVE = "is the keepalive session"
GATE_INPUT_TEXT = "input box holds text"
GATE_COPIED = "copied by hand"


def attached_cell(clients: tuple[registry.Client, ...] | None) -> str:
    """`iterm+tmux:cc` (each place once), `-` for nobody, `?` when unreadable."""
    if clients is None:
        return "?"
    labels = dict.fromkeys(process_tree.client_label(c.where) for c in clients)
    return "+".join(labels) or NOBODY


def iso_from_ms(epoch_ms: int) -> str:
    """`2026-12-13T09:30:00.000Z`: the form Claude's transcripts use."""
    moment = datetime.fromtimestamp(epoch_ms / 1000, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _moment(iso: str) -> datetime | None:
    """`iso` as an aware time (UTC when it names no zone); None for "" or a time not understood."""
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def newest(*isos: str) -> str:
    """The latest of `isos` (ISO 8601), as written; "" when none is understood."""
    dated = [(moment, iso) for iso in isos if (moment := _moment(iso)) is not None]
    return max(dated)[1] if dated else ""


def seconds_since(iso: str, now: float) -> int | None:
    """Whole seconds from `iso` to `now` (never negative); None for "" or a time not understood."""
    moment = _moment(iso)
    return None if moment is None else max(0, int(now - moment.timestamp()))


def ago(seconds: int | None) -> str:
    """A time column's cell: `format_age`, or `-` when the time is not known."""
    return "-" if seconds is None else format_age(seconds)


@dataclass(frozen=True)
class Column:
    """A column of the table and the picker.

    Its header, the `Row.as_dict` key it shows, and the table's text for it (the picker draws
    the same field its own way).
    """

    header: str
    key: str
    text: Callable[[Row], str]


# Every column a surface shows, in the table's order. Each names the field it shows, so a column
# with no `--json`/MCP field cannot exist (the parity test checks every key).
COLUMNS: tuple[Column, ...] = (
    Column("NAME", "name", lambda row: row.session.name or "(unnamed)"),
    Column("STATE", "state", lambda row: row.state.value + ("*" if row.escalation else "")),
    Column("RC", "rc", lambda row: row.rc),
    Column("BACKEND", "backend", lambda row: row.backend or NOT_APPLICABLE),
    Column("WHERE", "where", lambda row: row.where),
    Column("ATTACHED", "attached", lambda row: attached_cell(row.attached)),
    Column("ACCOUNT", "account", lambda row: row.session.account),
    Column("REPO", "repo", lambda row: row.repo),
    Column("STARTED", "age_s", lambda row: ago(row.age_s)),
    Column("AGENT", "last_agent_s", lambda row: ago(row.last_agent_s)),
    Column("USER", "last_user_s", lambda row: ago(row.last_user_s)),
    Column("UPDATED", "updated_s", lambda row: ago(row.updated_s)),
    Column("ID", "ref", lambda row: row.session.ref),
    Column("LAST", "last", lambda row: row.last[:40]),
)
ACCOUNT_KEY = "account"  # the column shown only when there is more than one account
TABLE_KEYS = tuple(column.key for column in COLUMNS)  # `ccs list --plain` shows every column


def columns(keys: tuple[str, ...], *, account: bool) -> tuple[Column, ...]:
    """The `COLUMNS` that `keys` name, in that order; ACCOUNT only with `account`."""
    by_key = {column.key: column for column in COLUMNS}
    return tuple(by_key[key] for key in keys if account or key != ACCOUNT_KEY)


@dataclass(frozen=True)
class Listing:
    """What `cc list` found, and whether each source answered."""

    rows: tuple[Row, ...]
    sources: dict[str, str] = field(default_factory=dict)
    multi: bool = False
    account_column: bool = False  # more than one account: the ACCOUNT column
    override: accounts.Override | None = None
    notices: tuple[str, ...] = ()  # accounts that are not ok, an unusable override

    def as_dict(self, *, raw: bool = True) -> dict[str, object]:
        data: dict[str, object] = {
            "sessions": [row.as_dict(raw=raw) for row in self.rows],
            "sources": dict(self.sources),
        }
        if self.multi:
            data["override"] = self.override.as_dict() if self.override else None
            data["notices"] = list(self.notices)
        return data


def read_sessions(
    ctx: Context,
    *,
    include_all: bool,
    reads: registry.Reading | None = None,
    live_only: bool = False,
) -> list[Session]:
    """Every record `claude agents --json [--all]` returns, parsed (every account's).

    In multi-account mode an account whose listing cannot be read makes this unreadable too: a
    session there could be the one asked for, and "not found" would be a guess.

    With `reads`, the records come from its one list. `live_only` asks for the live ones alone
    (who a caller is): that is the same in either mode, so it is taken from whichever list the
    reading holds.
    """
    if not ctx.multi:
        if reads is None:
            found = parse_agents(ctx.claude.agents_json(include_all=include_all))
        else:
            found = reads.agents(
                registry.Lister("", ctx.claude, Path(), Path()),
                include_all=reads.include_all if live_only else include_all,
            )
        if reads is None or reads.claim_follow():
            ctx.follow(found)
        return [s for s in found if s.live] if live_only else found
    sessions, unreadable = read_sessions_tolerant(
        ctx, include_all=include_all, reads=reads, live_only=live_only
    )
    if unreadable:
        reasons = "; ".join(f"{name}: {why}" for name, why in unreadable.items())
        msg = f"cannot read every account's sessions ({reasons})"
        raise SourceUnreadableError(msg)
    return sessions


def read_sessions_tolerant(
    ctx: Context,
    *,
    include_all: bool,
    reads: registry.Reading | None = None,
    live_only: bool = False,
) -> tuple[list[Session], dict[str, str]]:
    """Every readable account's records, and why each unreadable account could not be read."""
    listers = ctx.listers() or (registry.Lister("", ctx.claude, Path(), Path()),)
    sources: dict[str, str] = {}
    mode = reads.include_all if reads is not None and live_only else include_all
    found = registry._agents(listers, include_all=mode, sources=sources, reads=reads)  # ruff: ignore[private-member-access] the registry's own reader
    unreadable = {
        lister.account: sources[lister.source(AGENTS_SOURCE)]
        for lister in listers
        if sources[lister.source(AGENTS_SOURCE)] != "ok"
    }
    if reads is None or reads.claim_follow():
        ctx.follow(found)
    return ([s for s in found if s.live] if live_only else found), unreadable


def read_account_sessions(
    ctx: Context, account: Account | None, *, include_all: bool
) -> list[Session]:
    """One account's records (every record with no `[accounts]`)."""
    if account is None:
        return read_sessions(ctx, include_all=include_all)
    claude = ctx.claude_for(account)
    return parse_agents(claude.agents_json(include_all=include_all), account.name)


def _account_notices(ctx: Context) -> list[str]:
    """One line per account that cannot launch now (not logged in, a different login, …)."""
    config = ctx.config
    table = accounts.table(config)
    try:
        pins = accounts.read_pins(ctx.paths)
    except CcError as error:
        return [str(error)]

    def health(account: Account) -> list[str]:
        try:
            status = accounts.auth_status(ctx.claude_for(account), ctx.paths.home)
        except CcError as error:
            return [f"{account.name}: cannot read its login ({error})"]
        return accounts.identity_problems(account, ctx.paths.home, status, pins.get(account.name))

    with ThreadPoolExecutor(max_workers=len(table.accounts)) as pool:
        results = list(pool.map(health, table.accounts))
    return [line for lines in results for line in lines]


def _override_line(ctx: Context) -> tuple[accounts.Override | None, list[str]]:
    try:
        override = accounts.active_override(ctx.config, ctx.paths)
    except accounts.OverrideError as error:
        return None, [f"default override: {error}"]
    return override, ([f"default override: {override.describe()}"] if override else [])


def debug_log_of(paths: Paths, session: Session) -> Path:
    """A session's debug file: `<uuid>.debug.log` (issue #13 §1), else its job's `<id>.debug.log`.

    A job started before 0.8 keeps writing to the short-id file its saved `--debug-file` names.
    """
    if session.session_id:
        by_uuid = paths.debug_log(session.session_id)
        if by_uuid.exists() or not session.id:
            return by_uuid
    return paths.debug_log(session.id)


def _rc(ctx: Context, session: Session, now: float) -> str:
    if not session.live or session.kind not in {"background", "interactive"}:
        return NOT_APPLICABLE
    if not session.background and not ctx.paths.debug_log(session.session_id).exists():
        return NOT_APPLICABLE  # an interactive session cc did not start: no debug file to read
    since = (session.started_at_ms or 0) / 1000
    bridge = read_bridge(debug_log_of(ctx.paths, session), since)
    return "?" if bridge is None else bridge.rc(now)


def _records_tolerant(ctx: Context, sources: dict[str, str]) -> dict[str, sessions.Record] | None:
    """sessions.json, its status in `sources`; None when it cannot be read."""
    try:
        records = sessions.read(ctx.paths)
    except SourceUnreadableError as error:
        sources[SESSIONS_SOURCE] = str(error)
        return None
    sources[SESSIONS_SOURCE] = "ok"
    return records


def _home_name(ctx: Context) -> str:
    return ctx.config.accounts.home.name if ctx.config.accounts else ""


def _backend_of(
    session: Session, records: dict[str, sessions.Record] | None, *, managed: bool, where: str = ""
) -> str:
    """The BACKEND cell: where it runs when live, where `resume` starts it when stopped."""
    if session.live:
        if session.background:
            return sessions.BG
        # A live session on its cc record's tmux is tmux even when its pane is gone (issue #117).
        return sessions.TMUX if where in registry.TMUX_PLACEMENTS else EXTERNAL
    if records is None:
        return "?"
    if managed:
        return records[session.session_id].backend
    return sessions.BG if session.background else ""


def effective_state(session: Session, record: sessions.Record | None) -> Session:
    """`session` with what cc knows about a background job claude lists without a process.

    The one place that tells stopped, starting and dead apart: stopped when cc verifiably stopped
    this job, starting when it was started moments ago (claude lists a session before its process:
    https://github.com/code-is-magic/agent-sessions/issues/182), else dead.
    """
    if session.state is not State.DEAD:
        return session
    if record and session.id and record.stopped_job == session.id:
        return replace(session, raw_state="stopped")
    if _started_just_now(session, record):
        return replace(session, raw_state=STARTING_MARK)
    return session


def _started_just_now(session: Session, record: sessions.Record | None) -> bool:
    """Within `START_GRACE` of its start, by claude's record or cc's own note of the launch.

    Both are needed: a resumed job can keep the `startedAt` of its first start. A job that is
    `done` has finished a turn, so only cc's note can say that it is starting again.
    """
    if session.started_at_ms and session.raw_state != "done":
        return _within_grace(session.started_at_ms / 1000) or _launch_noted(record)
    return _launch_noted(record)


def _within_grace(began: float) -> bool:
    now = time.time()
    return now - START_GRACE < began <= now + 5


def _launch_noted(record: sessions.Record | None) -> bool:
    """Whether cc launched it moments ago and had not seen a process when it stopped waiting."""
    # A stop clears the note, so a note beside `stopped_job` was written by a start after the stop.
    if record is None or (record.stopped_job and not record.unconfirmed):
        return False
    if not record.starting_since:
        return False
    try:
        return _within_grace(datetime.fromisoformat(record.starting_since).timestamp())
    except ValueError:
        return False


def _note_counts(record: sessions.Record | None, seen: Observed) -> bool:
    """Whether cc's note of a launch still counts: a pane seen dead now ends it."""
    return _launch_noted(record) and not (seen.pane is not None and seen.pane.dead)


def _end_note(ctx: Context, uuid: str) -> None:
    """A stop ends cc's note of a launch (`_launch_noted`): the conversation was seen to run.

    A note that cannot be cleared only waits out its grace, so the stop itself is never failed.
    """
    with contextlib.suppress(CcError, OSError):
        sessions.update(
            ctx.paths,
            uuid,
            lambda r: None if r is None else replace(r, starting_since="", unconfirmed=""),
        )


launch_noted = _launch_noted  # the public name, for `ccs account rm`


def settled_state(ctx: Context, session: Session, records: dict[str, sessions.Record]) -> State:
    """Its `effective_state`, by its record only when cc manages it on this account."""
    managed = sessions.managed(records, session.session_id, session.account, _home_name(ctx))
    return effective_state(session, records[session.session_id] if managed else None).state


def _running_or_starting(ctx: Context) -> list[Session]:
    """Every session with a process, or still to get one: the live listing can leave those out."""
    records = _records_or_none(ctx.paths)
    return [
        s
        for s in read_sessions(ctx, include_all=True)
        if s.live or settled_state(ctx, s, records) is State.STARTING
    ]


def resolve_stoppable(ctx: Context, ref: str, found: list[Session]) -> Session:
    """`resolve_session` among the live sessions `found` and those still starting, together.

    Together, so that a name a live and a starting session share is refused, never guessed.
    """
    ids = {s.id for s in found if s.id}
    starting = [s for s in _running_or_starting(ctx) if not s.live and s.id not in ids]
    return resolve_session(ctx, ref, [*found, *starting])


def _row(
    ctx: Context,
    reg: registry.Registry,
    session: Session,
    records: dict[str, sessions.Record] | None,
    now: float,
) -> Row:
    managed = records is not None and sessions.managed(
        records, session.session_id, session.account, _home_name(ctx)
    )
    where = reg.placements.get(session.ref, registry.UNPLACED)
    record = records.get(session.session_id) if records and managed else None
    session = effective_state(session, record)
    crew: dict[str, object] | None = None
    if record and record.crew and records is not None:
        parent = record.crew.parent
        observed = [
            s
            for s in reg.sessions
            if s.session_id == parent
            and sessions.managed(records, s.session_id, s.account, _home_name(ctx))
        ]
        parent_row = min(
            observed, key=lambda s: (not s.live, -(s.started_at_ms or 0)), default=None
        )
        crew = {
            "parent": parent,
            "parent_name": (
                parent_row.name
                if parent_row
                else records[parent].name
                if parent in records
                else None
            ),
            "depth": record.crew.depth,
            "independent": record.crew.independent,
            "children": len(lineage.children_of(records, session.session_id)),
        }
    agent_at, user_at = reg.messages.get(session.ref, ("", ""))
    return Row(
        session=session,
        rc=_rc(ctx, session, now),
        where=where,
        last=reg.last.get(session.ref, ""),
        multi=ctx.multi,
        backend=_backend_of(session, records, managed=managed, where=where),
        managed=managed,
        bg_id=reg.bg_ids.get(session.ref, session.id if session.background else ""),
        crew=crew,
        agents=reg.agents.get(session.ref, 0),
        attached=_attached_of(reg, session),
        chosen_by=(record.chosen_by or None) if record else None,
        last_agent_at=agent_at,
        last_user_at=user_at,
        now=now,
    )


def _attached_of(reg: registry.Registry, session: Session) -> tuple[registry.Client, ...] | None:
    """Its attached terminals; None when they cannot be read.

    A live background session's `claude attach` clients, or the clients of a live tmux-backed
    session's tmux session (issue #79); nobody for any other session.
    """
    if session.background and session.live:
        found = reg.attached
    elif reg.placements.get(session.ref) == registry.TMUX_PLACEMENT:
        found = reg.tmux_attached
    else:
        return ()
    return None if found is None else found.get(session.ref, ())


def _with_message_times(
    ctx: Context, reg: registry.Registry, shown: list[Session]
) -> registry.Registry:
    """`reg` with the message times of every session in `shown`, from its transcript (#57)."""
    listers = ctx.listers() or (
        registry.Lister("", ctx.claude, ctx.paths.projects_dir, ctx.paths.transcript_cache),
    )
    wanted = [s for s in shown if s.ref not in reg.messages]
    return replace(reg, messages={**registry.message_times(listers, wanted), **reg.messages})


def session_row(
    ctx: Context, session: Session, caller: Caller | None = None
) -> tuple[Row, dict[str, str]]:
    """`session` as `ccs list --json` shows it now, and how each source's read went.

    Every source is read again: a full `--all` listing without transcripts (every account's
    `claude agents --json --all`, `ps`, the legacy tmux servers, sessions.json), about as slow as
    `ccs list`. That is the price of a per-session MCP result matching the listing exactly.

    The registry's record for the same job stands for it, else one for the same conversation
    (live first; never matched on an empty conversation id), else `session` itself. So a session
    just stopped or started reads as `ccs list` would show it next.
    """
    now = time.time()
    reg = ctx.read(include_all=True, with_transcripts=False)
    sources = dict(reg.sources)
    records = _records_tolerant(ctx, sources)
    mine = [s for s in reg.sessions if s.account == session.account]
    by_job = [s for s in mine if session.id and s.id == session.id]
    by_uuid = [s for s in mine if session.session_id and s.session_id == session.session_id]
    found = by_job or by_uuid
    current = min(found, key=lambda s: (not s.live, -(s.started_at_ms or 0)), default=session)
    approvals = _approvals(ctx, records, sources, caller)
    return replace(
        _row(ctx, _with_message_times(ctx, reg, [current]), current, records, now),
        escalation=approvals.get(current.session_id, ""),
    ), sources


def _approvals(
    ctx: Context,
    records: dict[str, sessions.Record] | None,
    sources: dict[str, str],
    caller: Caller | None,
    reads: registry.Reading | None = None,
) -> dict[str, str]:
    if caller is not None and caller.origin == "unknown":
        return {}
    if records is not None:
        try:
            return {
                str(item["session"]): str(item["request"])
                for item in escalation.pending(ctx, caller, reads)
            }
        except CcError as error:
            sources["crew escalations"] = str(error)
    return {}


def _recent_enough(session: Session, now: float, days: int) -> bool:
    if session.live or session.started_at_ms is None:
        return True
    return now - session.started_at_ms / 1000 <= days * 86400


def list_sessions(  # ruff: ignore[too-many-arguments] one keyword per input of a listing
    ctx: Context,
    *,
    include_all: bool = False,
    now: float | None = None,
    account: str = "",
    every_age: bool = False,
    caller: Caller | None = None,
    reads: registry.Reading | None = None,
) -> Listing:
    """Spec §4.5: every session, sorted waiting → busy → idle → failed → stopped, then by recency.

    An unreadable source is reported in `sources` and the listing is empty; the CLI shows the
    reason, never a bare empty table. In multi-account mode each row carries its account, and the
    active default override and every account that cannot launch are reported too; `account`
    shows one account's sessions only. `every_age` keeps stopped sessions older than
    `[list] show_stopped_days` (the `resume` picker offers everything `resume` takes).

    `reads` is what the caller already read for this one command; without it the listing makes its
    own, so its parts share one reading of `claude agents` and `ps` and no more.
    """
    now = time.time() if now is None else now
    reads = reads or registry.Reading(include_all=include_all)
    if account:
        accounts.get(ctx.config, account)
    notices: list[str] = []
    if ctx.multi:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(_account_notices, ctx)
            reg = ctx.read(include_all=include_all, reads=reads)
            notices = [*pending.result(), *bridge_problems(ctx, reg.running_jobs)]
    else:
        reg = ctx.read(include_all=include_all, reads=reads)
    follow_rotation(ctx.paths.log_dir)
    days = ctx.config.list.show_stopped_days
    records = _records_tolerant(ctx, reg.sources)
    shown = [
        s
        for s in reg.sessions
        if (every_age or _recent_enough(s, now, days)) and (not account or s.account == account)
    ]
    reg = _with_message_times(ctx, reg, shown)
    approvals = _approvals(ctx, records, reg.sources, caller, reads)
    rows = tuple(
        sorted(
            (
                replace(_row(ctx, reg, s, records, now), escalation=approvals.get(s.session_id, ""))
                for s in shown
            ),
            key=row_sort_key,
        )
    )
    if not ctx.multi:
        return Listing(rows=rows, sources=reg.sources)
    override, override_lines = _override_line(ctx)
    table = accounts.table(ctx.config)
    return Listing(
        rows=rows,
        sources=reg.sources,
        multi=True,
        account_column=len(table.accounts) > 1,
        override=override,
        notices=tuple(override_lines + notices + accounts.usage_notices(ctx.config, ctx.paths)),
    )


def row_sort_key(row: Row) -> tuple[int, int]:
    """`sort_key` on the STATE a row shows: busy with subagents sorts among the busy."""
    return (SORT_ORDER[row.state], -(row.session.started_at_ms or 0))


def aged(listing: Listing, now: float | None) -> Listing:
    """`listing` with every row's ages as of `now` (None: as read)."""
    if now is None:
        return listing
    return replace(listing, rows=tuple(replace(row, now=now) for row in listing.rows))


def _padded(cell: str, width: int, sgr: str) -> str:
    """`cell` padded to `width`, drawn in the SGR colour `sgr` ("" for none)."""
    shown = f"\x1b[{sgr}m{cell}\x1b[0m" if sgr and cell else cell
    return shown + " " * (width - len(cell))


def format_plain(
    listing: Listing, now: float | None = None, colours: Mapping[str, str] | None = None
) -> str:
    """The `--plain` table, followed by one line per source that is not `ok`.

    The ages are as of the listing's read, or of `now` when given. With `colours` (account →
    SGR, for a terminal) each ACCOUNT cell is drawn in its account's colour.
    """
    listing = aged(listing, now)
    shown = columns(TABLE_KEYS, account=listing.account_column)
    header = tuple(column.header for column in shown)
    table = [tuple(column.text(row) for column in shown) for row in listing.rows]
    lines: list[str] = []
    if table:
        widths = [max(len(cells[i]) for cells in (header, *table)) for i in range(len(header))]
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(header)).rstrip())
        tints = colours or {}
        for row, cells in zip(listing.rows, table, strict=True):
            sgr = tints.get(row.session.account, "")
            lines.append(
                "  ".join(
                    _padded(cell, widths[i], sgr if c.key == ACCOUNT_KEY else "")
                    for i, (c, cell) in enumerate(zip(shown, cells, strict=True))
                ).rstrip()
            )
    elif all(status == "ok" for status in listing.sources.values()):
        lines.append("no sessions")
    lines.extend(f"({name}) {status}" for name, status in listing.sources.items() if status != "ok")
    lines.extend(listing.notices)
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
    owners = sorted({s.account for s in by_id})
    if len(owners) > 1:
        msg = f"{ref} matches sessions on {', '.join(owners)}; cc will not guess which one"
        raise CcError(msg)
    if by_id:  # one conversation can have an ended job and a live one: the live one stands for it
        return min(by_id, key=lambda s: (not s.live, -(s.started_at_ms or 0)))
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


def elsewhere_error(ref: str, owners: Iterable[str], only: str) -> CcError:
    """The refusal of a session `--account` leaves out: it names the account that has it."""
    return CcError(
        f"{ref} is on {', '.join(sorted(set(owners)))}, not {only}; "
        f"--account {only} only reaches sessions on {only}"
    )


def _names(session: Session, ref: str) -> bool:
    """Whether `ref` is the session's name, short id, uuid or tmux session name."""
    uuid = session.session_id
    return ref in {session.name, session.id, uuid, tmux.session_name(uuid) if uuid else ""}


def _owners_elsewhere(ctx: Context, ref: str) -> set[str]:
    """The accounts that have a session `ref` names, stopped ones too; none when `ctx.only` does.

    Read only once `ref` failed to resolve on `ctx.only`, so an unreadable account is left out.
    """
    found, _ = read_sessions_tolerant(ctx, include_all=True)
    stopped = registry.record_sessions(_records_or_none(ctx.paths), found, _home_name(ctx))
    owners = {s.account for s in (*found, *stopped) if ref and _names(s, ref)}
    return set() if ctx.only in owners else owners


def resolve_session(ctx: Context, ref: str, found: list[Session]) -> Session:
    """`resolve`, plus the live sessions cc runs in tmux (issue #13 §5 REF).

    A tmux-backed session is an interactive record whose uuid cc manages; it is named by its name,
    its uuid, or its tmux session `agents-<hex>`. Anything else resolves as `resolve` does. With
    `ctx.only`, just that account's sessions can match, and one that is only on another account is
    refused by that account's name.
    """
    if not ctx.only:
        return _resolve_session(ctx, ref, found)
    try:
        return _resolve_session(ctx, ref, [s for s in found if s.account == ctx.only])
    except CcError as error:
        owners = _owners_elsewhere(ctx, ref)
        if owners:
            raise elsewhere_error(ref, owners, ctx.only) from error
        raise


def _resolve_session(ctx: Context, ref: str, found: list[Session]) -> Session:
    records = _records_or_none(ctx.paths)
    managed = [s for s in found if s.kind == "interactive" and s.live and s.session_id in records]
    if ref.startswith(tmux.PREFIX):
        named = [s for s in managed if tmux.session_name(s.session_id) == ref]
        if len(named) == 1:
            return named[0]
    try:
        return resolve(ref, found)
    except CcError:
        named = [s for s in managed if ref in {s.session_id, s.name}]
        if len(named) == 1:
            return named[0]
        raise


@dataclass(frozen=True)
class AttachTarget:
    """What to run to attach to a session, in which environment, and whose session it is."""

    argv: list[str]
    env: dict[str, str] | None
    ref: str
    switch: bool = False  # `tmux switch-client`: returns at once, there is nothing to wait on
    account: str = ""  # the session's; `ref` names one session on it


def attach_target(ctx: Context, ref: str, *, nest: bool = False) -> AttachTarget:
    """How to open `ref` here: `claude attach <id>` (bg), or the agents server's tmux (§3 Attach).

    Inside the agents server, the client is switched. Inside another tmux server attaching would
    nest, so it is refused unless `nest`; a `$TMUX` whose socket is gone counts as no tmux.
    """
    session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    account = ctx.account(session.account)
    if session.background:
        ended = effective_state(session, sessions.get(ctx.paths, session.session_id))
        if not ended.live and ended.state in RESUMABLE_STATES:  # claude still lists a dead job
            msg = (
                f"{session.name or session.ref} is {ended.state.value}; "
                f"`ccs resume {session.session_id}` brings it back"
            )
            raise CcError(msg)
        argv = ctx.claude_for(account).attach_argv(session.id)
        return AttachTarget(argv, ctx.exec_env(account), session.ref, account=session.account)
    seen = observe(ctx, session.session_id, account)
    seen.refuse_unsure(session.name or session.ref)
    if seen.where is not Where.TMUX or seen.pane is None:
        msg = f"{session.name or session.ref} is not running in cc's tmux ({seen.where.value})"
        raise CcError(msg)
    agents_server(ctx).select(seen.pane.id)
    target = _pane_attach(ctx, session.session_id, session.ref, nest=nest)
    if isinstance(target, str):
        raise CcError(target)
    return replace(target, account=session.account)


def _pane_attach(ctx: Context, uuid: str, ref: str, *, nest: bool = False) -> AttachTarget | str:
    """How to open a tmux session from this terminal (§3 Attach), or why it cannot be.

    Inside the agents server: `switch-client`. Inside another tmux server: a refusal (nesting),
    unless `nest`. Anywhere else, or with a `$TMUX` whose socket is gone: `tmux attach`.
    """
    server = agents_server(ctx)
    name = tmux.session_name(uuid)
    inside = tmux.inside(clean_env().get("TMUX"), server)
    if inside:
        return AttachTarget(server.switch_argv(name), None, ref, switch=True)
    if inside is False and not nest:
        return (
            f"this terminal is inside another tmux server; run `tmux -L {server.name} attach -t "
            f"={name}` in a plain tab, or `ccs attach --nest {ref}`"
        )
    env = {k: v for k, v in clean_env().items() if k != "TMUX"} if inside is False else None
    return AttachTarget(server.attach_argv(name), env, ref)


def attach_argv(ctx: Context, ref: str) -> list[str]:
    """What the CLI execs for `cc attach <id|name>`: `claude attach <id>`, from live state."""
    return attach_command(ctx, ref)[0]


def attach_command(ctx: Context, ref: str) -> tuple[list[str], dict[str, str] | None]:
    """The attach argv and the environment to exec it in (its account's; `None`: inherit)."""
    target = attach_target(ctx, ref)
    return target.argv, target.env


@dataclass
class StopResult:
    stopped: list[str] = field(default_factory=list)
    skipped_independent: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    by: str = "cli"
    cascade: bool = True


def lifecycle_event(
    ctx: Context, kind: str, uuid: str, by: str, root: str, reason: str = ""
) -> None:
    events.append(
        ctx.paths,
        {
            "kind": kind,
            "session": uuid,
            "by": by,
            "cascade_root": root,
            "reason": reason,
            "at": sessions.now_iso(),
        },
    )


def raise_audited(error: CcError, write: Callable[[], object]) -> NoReturn:
    """Write the audit line for a failure, then raise `error` itself.

    A write that fails adds a line to the message; it never changes the error's type or exit code
    (a "cannot tell" start must stay one: https://github.com/code-is-magic/agent-sessions/issues/204).
    """
    try:
        write()
    except (CcError, OSError) as audit_error:
        error.args = (f"{error}; additionally, audit persistence failed: {audit_error}",)
    raise error


@contextlib.contextmanager
def audit_lifecycle_failure(ctx: Context, kind: str, ref: str, by: str) -> Generator[None]:
    try:
        yield
    except CcError as error:
        reason = str(error)
        raise_audited(error, lambda: lifecycle_event(ctx, kind, ref, by, ref, reason))


def stop_session(
    ctx: Context,
    ref: str,
    *,
    force: bool = False,
    pacing: Pacing | None = None,
    result: StopResult | None = None,
    found: Chosen | None = None,
) -> Session:
    """Stop descendants first, then the target; preserve the target's historical return value.

    `found` is a session the caller already resolved. It is not looked up again by `ref`, but
    once the lifecycle lock is held it is found again in the fresh listing by its account and
    job id (a tmux row has none: its conversation id), and refused, before any descendant is
    stopped, when that job has ended, moved account, or its conversation runs as another job.
    """
    outcome = result if result is not None else StopResult()
    with contextlib.ExitStack() as stack:
        with audit_lifecycle_failure(ctx, "stop-failed", ref, outcome.by):
            stack.enter_context(keepalive.crew_lifecycle_lock(ctx.paths))
        return _stop_session_locked(
            ctx, ref, force=force, pacing=pacing, outcome=outcome, resolved=found
        )


@dataclass(frozen=True)
class Chosen:
    """A session a caller picked before the stop: the stop checks it is still that job.

    `still` is the caller's own test that the fresh row is still what it meant to stop.
    """

    session: Session
    still: Callable[[Session], bool] | None = None


def _lock_key(session: Session) -> str:
    """The lock other ccs commands take for it: its conversation, else (starting) its job."""
    return session.session_id or session.id


def _runs(ctx: Context, session: Session, records: dict[str, sessions.Record]) -> bool:
    """A process exists for it, or it is still starting (a stopped job keeps its row)."""
    return session.live or settled_state(ctx, session, records) is State.STARTING


def _confirm_root(ctx: Context, picked: Chosen) -> Session:
    """The chosen job as it is now, or a refusal: the same job, running, and alone on its chat.

    Read from the FULL listing of every account and `ps`, under the lock of the conversation the
    root has now. It must still be listed, running or starting, on the conversation it was chosen
    with; no other running or starting job, account or pane may run that conversation, nor a
    process outside cc. A job that is gone from the listing, or listed as stopped, has ended: the
    caller chose it, so nothing is stopped.
    """
    chosen = picked.session
    who = chosen.name or chosen.ref
    rows = read_sessions(ctx, include_all=True)  # any account unreadable: refused, as everywhere
    records = _records_or_none(ctx.paths)
    same = next(
        (
            s
            for s in rows
            if s.account == chosen.account
            and s.background == chosen.background
            and (s.id == chosen.id if chosen.id else s.session_id == chosen.session_id)
        ),
        None,
    )
    uuid = (same.session_id if same is not None else "") or chosen.session_id
    key = (same.account, same.background, same.id) if same is not None else None
    others = [
        s
        for s in rows
        if uuid
        and s.session_id == uuid
        and _runs(ctx, s, records)
        and (s.account, s.background, s.id) != key
    ]
    if others:
        where = ", ".join(
            sorted({f"{s.account or 'this account'} ({s.kind} {s.ref})" for s in others})
        )
        msg = (
            f"not stopping {who}: its conversation now also runs as {where}; "
            f"`ccs ls` shows what runs now"
        )
        raise CcError(msg)
    if same is None or not _runs(ctx, same, records):
        msg = (
            f"not stopping {who}: that job has ended since it was chosen; `ccs ls` shows what runs"
        )
        raise CcError(msg)
    if not chosen.id and chosen.pid is not None and same.pid != chosen.pid:
        msg = (  # a tmux row has no job id: the process is what was chosen
            f"not stopping {who}: it was replaced since it was chosen (another process runs it "
            f"now); `ccs ls` shows what runs"
        )
        raise CcError(msg)
    if chosen.session_id and same.session_id != chosen.session_id:
        msg = (
            f"not stopping {who}: that job now runs another conversation (/clear or /resume); "
            f"stop it again to stop the session as it is now"
        )
        raise CcError(msg)
    seen = observe(ctx, uuid, ctx.account(same.account))
    seen.refuse_unsure(who)
    if (seen.live is None or seen.live.id != same.id) and settled_state(
        ctx, same, records
    ) is not State.STARTING:
        msg = (  # listed with a pid that is gone: nothing runs
            f"not stopping {who}: that job has ended since it was chosen; `ccs ls` shows what runs"
        )
        raise CcError(msg)
    if seen.where is Where.EXTERNAL or (seen.live is not None and seen.live.id != same.id):
        msg = f"not stopping {who}: its conversation now runs elsewhere (`ccs ls`)"
        raise CcError(msg)
    if picked.still is not None and not picked.still(same):
        msg = f"not stopping {who}: it is no longer what was chosen (`ccs ls`)"
        raise CcError(msg)
    return same


def _lock_confirmed_root(ctx: Context, held: contextlib.ExitStack, picked: Chosen) -> Session:
    """Lock the root's conversation and confirm the root under that lock, in at most two tries.

    The key can change between the look and the lock (a job gets its conversation id): the first
    lock is then let go, never held with another, and the second try confirms under the new key.
    """
    key = _lock_key(picked.session)
    for _ in range(2):
        attempt = contextlib.ExitStack()
        attempt.enter_context(keepalive.session_lock(ctx.paths, key))
        try:
            confirmed = _confirm_root(ctx, picked)
        except BaseException:
            attempt.close()
            raise
        if _lock_key(confirmed) == key:
            held.enter_context(attempt.pop_all())
            return confirmed
        attempt.close()
        key = _lock_key(confirmed)
    who = picked.session.name or picked.session.ref
    msg = f"not stopping {who}: its conversation changed twice while it waited; stop it again"
    raise CcError(msg)


def _stop_session_locked(
    ctx: Context,
    ref: str,
    *,
    force: bool,
    pacing: Pacing | None,
    outcome: StopResult,
    resolved: Chosen | None = None,
) -> Session:
    with audit_lifecycle_failure(ctx, "stop-failed", ref, outcome.by):
        found = read_sessions(ctx, include_all=False)
        if resolved is not None:  # the caller chose the job: confirmed under its lock below
            target = resolved.session
        else:
            try:
                target = resolve_stoppable(ctx, ref, found)
            except CcError:
                target = _stopped_tmux(ctx, ref)
                if target is None:
                    raise
        root = target.session_id or target.id
        entry = keepalive_entry(ctx, target)
    if entry is not None and not force:
        msg = (
            f"{target.name or target.ref} is the keepalive session {entry.key!r}; "
            "`cc stop --force` pauses its supervision and stops it"
        )
        lifecycle_event(ctx, "stop-skipped", root, outcome.by, root, msg)
        raise CcError(msg)
    if resolved is not None:
        return _stop_chosen(ctx, resolved, found, force=force, pacing=pacing, outcome=outcome)
    with audit_lifecycle_failure(ctx, "stop-failed", root, outcome.by):
        events.validate(ctx.paths)
        _cascade(ctx, target, found, outcome, pacing)
    try:
        _stop_one(ctx, target, force=force, pacing=pacing)
    except CcError as error:
        lifecycle_event(ctx, "stop-failed", root, outcome.by, root, str(error))
        raise
    outcome.stopped.append(root)
    lifecycle_event(ctx, "stop", root, outcome.by, root)
    return target


def _stop_chosen(
    ctx: Context,
    picked: Chosen,
    found: list[Session],
    *,
    force: bool,
    pacing: Pacing | None,
    outcome: StopResult,
) -> Session:
    """Stop the job a caller chose, and only that job (MCP stop, the supervisor's extra copies).

    The lock of the root's conversation is held from the check that confirms the job to its stop,
    children included. Lock order: crew lifecycle, then this one, then each child's; no one takes
    a child's lock and then the root's, and the crew lock serializes every other cascade. Holding
    it keeps ccs's own actors from swapping the job meanwhile; only claude itself can, outside our
    locks, and `stop_held` refuses a job that is not the chosen one. With many slow children the
    root's lock is held for as long as they take.
    """
    root = _lock_key(picked.session)
    pid = picked.session.pid if not picked.session.id else None  # a tmux row: that process
    with contextlib.ExitStack() as held:
        with audit_lifecycle_failure(ctx, "stop-failed", root, outcome.by):
            target = _lock_confirmed_root(ctx, held, picked)
            root = _lock_key(target)
            events.validate(ctx.paths)
            _cascade(ctx, target, found, outcome, pacing)
        try:
            _stop_one(ctx, target, force=force, pacing=pacing, held=True, only=(target.id, pid))
        except CcError as error:
            lifecycle_event(ctx, "stop-failed", root, outcome.by, root, str(error))
            raise
    outcome.stopped.append(root)
    lifecycle_event(ctx, "stop", root, outcome.by, root)
    return target


def _cascade(
    ctx: Context,
    target: Session,
    found: list[Session],
    outcome: StopResult,
    pacing: Pacing | None,
) -> None:
    root = target.session_id or target.id
    ordered = _cascade_order(ctx, root, outcome)
    records = sessions.read(ctx.paths)
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    # Read again: a child can have got its process, or have been started, since `found`.
    fresh = _running_or_starting(ctx) if ordered else []
    live = {
        s.session_id: s
        for s in (*(s for s in found if s.live), *fresh)
        if s.session_id and sessions.managed(records, s.session_id, s.account, home)
    }
    for child in ordered:
        session = live.get(child)
        if session is None:
            if any(s.session_id == child and s.live for s in found):
                reason = "session is not managed on this account"
                outcome.skipped.append({"session": child, "reason": reason})
                lifecycle_event(ctx, "stop-skipped", child, outcome.by, root, reason)
            elif _launch_noted(records[child]):
                reason = "still starting and not listed by claude yet; stop it again shortly"
                outcome.failed.append({"session": child, "reason": reason})
                lifecycle_event(ctx, "stop-failed", child, outcome.by, root, reason)
            continue
        entry = keepalive_entry(ctx, session)
        if entry is not None:
            reason = f"keepalive session {entry.key!r}"
            outcome.skipped.append({"session": child, "reason": reason})
            lifecycle_event(ctx, "stop-skipped", child, outcome.by, root, reason)
            continue
        try:
            _stop_one(ctx, session, force=False, pacing=pacing)
        except CcError as error:
            outcome.failed.append({"session": child, "reason": str(error)})
            lifecycle_event(ctx, "stop-failed", child, outcome.by, root, str(error))
        else:
            outcome.stopped.append(child)
            lifecycle_event(ctx, "stop", child, outcome.by, root)


def _cascade_order(ctx: Context, root: str, outcome: StopResult) -> list[str]:
    records = sessions.read(ctx.paths)
    ordered: list[str] = []
    seen = {root}

    stack = (
        [(child, False) for child in reversed(lineage.children_of(records, root))]
        if outcome.cascade
        else []
    )
    while stack:
        node, expanded = stack.pop()
        if expanded:
            ordered.append(node)
            continue
        if node in seen:
            continue
        seen.add(node)
        record = records[node]
        if record.crew and record.crew.independent:
            outcome.skipped_independent.append(node)
            lifecycle_event(ctx, "stop-skipped", node, outcome.by, root, "independent")
            continue
        stack.append((node, True))
        stack.extend((child, False) for child in reversed(lineage.children_of(records, node)))
    return ordered


def _stop_one(
    ctx: Context,
    session: Session,
    *,
    force: bool,
    pacing: Pacing | None,
    held: bool = False,
    only: tuple[str, int | None] | None = None,
) -> None:
    """Stop one session under its own lock (`held`: the caller already holds it).

    `only`, when given, is the (job id, pid) that may be stopped: the pid is for a job without an
    id (a tmux pane), else None.
    """
    entry = keepalive_entry(ctx, session)
    if entry is not None:
        if not force:
            msg = (
                f"{session.name or session.ref} is the keepalive session {entry.key!r}; "
                "`cc stop --force` pauses its supervision and stops it"
            )
            raise CcError(msg)
        keepalive.set_paused(ctx.paths, entry.key, paused=True)
    if not session.live and not session.session_id:  # nothing to observe it by
        msg = f"{session.name or session.ref} has no conversation id yet; stop it again shortly"
        raise CcError(msg)
    with contextlib.ExitStack() as stack:
        if not held:
            stack.enter_context(keepalive.session_lock(ctx.paths, session.session_id or session.id))
        args = (ctx, session.session_id, ctx.account(session.account), pacing or Pacing())
        if only is not None:
            stop_held(*args, job=only[0], pid=only[1])
        else:
            stop_held(*args)


def crew_target(ctx: Context, caller: Caller, ref: str) -> str:
    """Resolve and authorize a managed descendant without widening scope on errors."""
    records = sessions.read(ctx.paths)
    reg = ctx.read(include_all=True, with_transcripts=True)
    target = resolve_resumable(ref, reg, ctx.only)
    uuid = target.session_id
    record = records.get(uuid)
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    if not record or not sessions.managed(records, uuid, target.account, home):
        msg = "session is not unambiguously managed; choose a managed session"
        raise CcError(msg)
    if caller.uuid is None and caller.origin == "cli":
        return uuid  # the owner at a terminal: the only caller without a lineage
    if caller.uuid is None:
        raise CcError(UNIDENTIFIED_CALLER)
    if uuid not in lineage.descendants_of(records, caller.uuid):
        msg = "session is not your descendant; choose your own descendant"
        raise CcError(msg)
    return uuid


UNIDENTIFIED_CALLER = "cannot identify the calling session; refusing"


def caller_label(caller: Caller | None) -> str:
    """Who to record as acting: the session's uuid; "cli" only for the CLI's owner caller."""
    if caller is None:
        return "unknown"
    if caller.uuid:
        return caller.uuid
    return "cli" if caller.origin == "cli" else "unknown"


def crew_stop(ctx: Context, caller: Caller, ref: str) -> StopResult:
    """Stop a crew descendant, authorizing it under the same lifecycle lock as the stop (#99)."""
    outcome = StopResult(by=caller_label(caller))
    with contextlib.ExitStack() as stack:
        with audit_lifecycle_failure(ctx, "stop-failed", ref, outcome.by):
            stack.enter_context(keepalive.crew_lifecycle_lock(ctx.paths))
            uuid = crew_target(ctx, caller, ref)
        _stop_session_locked(ctx, uuid, force=False, pacing=None, outcome=outcome)
    return outcome


def crew_resume(ctx: Context, caller: Caller, ref: str) -> NewResult:
    """Resume a crew descendant, authorizing it under the same lifecycle lock as the resume."""
    by = caller_label(caller)
    with contextlib.ExitStack() as stack, audit_lifecycle_failure(ctx, "resume", ref, by):
        stack.enter_context(keepalive.crew_lifecycle_lock(ctx.paths))
        uuid = crew_target(ctx, caller, ref)
        started = _resume_start(ctx, uuid, _ResumeOptions(detach=True))
    # The crew lock is released: the finish step waits up to rc_wait + FIND_WAIT (#99 review).
    with audit_lifecycle_failure(ctx, "resume", uuid, by):
        return _resume_finish(ctx, started, Pacing(), by)


def crew_send_resume(ctx: Context, uuid: str, by: str, authorize: Callable[[], None]) -> NewResult:
    """Resume a stopped `crew_send` recipient, authorizing it under the lifecycle lock.

    `authorize` re-checks the sender's scope while the crew cannot change, and the launch runs in
    the same hold; the slow finish runs after the lock is released, as in `crew_resume`
    (https://github.com/code-is-magic/agent-sessions/issues/133).
    """
    with contextlib.ExitStack() as stack, audit_lifecycle_failure(ctx, "resume", uuid, by):
        stack.enter_context(keepalive.crew_lifecycle_lock(ctx.paths))
        authorize()
        started = _resume_start(ctx, uuid, _ResumeOptions(detach=True))
    with audit_lifecycle_failure(ctx, "resume", uuid, by):
        return _resume_finish(ctx, started, Pacing(), by)


def crew_detach(ctx: Context, caller: Caller, ref: str) -> str:
    by = caller_label(caller)
    uuid = ref
    try:
        with keepalive.crew_lifecycle_lock(ctx.paths):
            uuid = crew_target(ctx, caller, ref)
            events.validate(ctx.paths)
            with keepalive.session_lock(ctx.paths, uuid):
                _detach_held(ctx, uuid)
    except CcError as error:
        lifecycle_event(ctx, "detach", uuid, by, uuid, str(error))
        raise
    lifecycle_event(ctx, "detach", uuid, by, uuid)
    return uuid


def _detach_held(ctx: Context, uuid: str) -> None:
    def change(record: sessions.Record | None) -> sessions.Record:
        if record is None or record.conflict or record.crew is None:
            msg = "session has no crew parent; choose a crew descendant"
            raise CcError(msg)
        return replace(record, crew=replace(record.crew, independent=True))

    sessions.update(ctx.paths, uuid, change)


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


class CompletionKind(StrEnum):
    """Which sessions a command's argument can name."""

    LIVE = "live"  # attach, stop, peek, send, rename, heal, restart: a live background session
    RESUMABLE = "resumable"  # resume: a background session that stopped, failed or died
    ADOPTABLE = "adoptable"  # adopt: a live interactive session outside cc


# (value, description): zsh shows `value -- description`.
Candidate = tab.Candidate
RESUMABLE_STATES = tab.RESUMABLE_STATES


def completion_candidates(
    kind: CompletionKind,
    incomplete: str,
    load: Callable[[], Context] = Context.load,
    now: float | None = None,
    account: str = "",
) -> list[Candidate]:
    """The sessions an argument of `kind` can name, as (value, description), in `cc list` order.

    The value is the session's name; its id (the pid for an interactive session) is offered too
    when it has no name, when several candidates share the name (which then refuses to resolve),
    or when `incomplete` already starts it. Live listings only (spec §4.5: never transcripts);
    completion cannot report an error, so an unreadable account just contributes nothing.
    `account` offers that account's sessions only (`ccs --account NAME`).

    A list saved by an earlier Tab a few seconds ago answers without listing (`tab`); only
    completion ever reads it. A listing that read every account is saved for the next Tab.
    """
    now = time.time() if now is None else now
    began = time.time()  # the listing begins here: a change made after this is not in it
    try:
        ctx = load()
        every = kind is CompletionKind.RESUMABLE
        saved = tab.load(ctx.paths.home, scope="all" if every else tab.LIVE, now=now)
        if saved is not None:
            return tab.candidates(
                kind, incomplete, saved.entries, multi=saved.multi, now=now, account=account
            )
        found, unreadable = read_sessions_tolerant(ctx, include_all=every)
    except CcError:
        return []
    records = _records_or_none(ctx.paths)
    if every:
        found = [*found, *registry.record_sessions(records, found, _home_name(ctx))]
    entries = _tab_entries(found, frozenset(records))
    if not unreadable:  # an account that could not be read is never saved as having no sessions
        scope = "all" if every else tab.LIVE
        tab.save(ctx.paths.home, entries, multi=ctx.multi, scope=scope, started=began)
    return tab.candidates(kind, incomplete, entries, multi=ctx.multi, now=now, account=account)


def _tab_entries(found: list[Session], managed: frozenset[str]) -> list[tab.Entry]:
    """What completion keeps of each session (`tab.Entry`)."""
    return [
        tab.Entry(
            s.kind,
            s.live,
            s.state.value,
            s.name,
            s.id,
            s.pid,
            s.account,
            worktrees.repo_label(s.cwd),
            s.started_at_ms,
            s.session_id in managed,
        )
        for s in found
    ]


def _home_config() -> Config:
    return load_config(Path.home())


def account_candidates(
    incomplete: str, *, pools: bool, load: Callable[[], Config] = _home_config
) -> list[Candidate]:
    """Account names (and pool names, with `pools`) for `--account`/`--pool`; none without accounts.

    An account reads `Work (home) · default`: its label, whether it is the home account, and
    whether `[accounts] default` names it. A pool reads `pool: a, b`.
    """
    try:
        config = load()
    except CcError:
        return []
    if config.accounts is None:
        return []
    table = config.accounts
    found: list[Candidate] = []
    for account in table.accounts:
        parts = [account.label, "(home)" if account.home else ""]
        detail = " ".join(p for p in parts if p) or "account"
        found.append((account.name, detail))
    if pools:
        found.extend((pool, f"pool: {', '.join(members)}") for pool, members in table.pools)
    marked = [(v, f"{d} · default" if v == table.default else d) for v, d in found]
    return [(v, d) for v, d in marked if v.startswith(incomplete)]


def keepalive_candidates(
    incomplete: str, load: Callable[[], Config] = _home_config, only: str = ""
) -> list[Candidate]:
    """`[[keepalive]]` keys, and the session names they keep, as `keepalive · <dir> · <account>`.

    `only` offers the entries that run on that account.
    """
    try:
        config = load()
    except CcError:
        return []
    home = config.accounts.home.name if config.accounts else ""
    candidates: dict[str, str] = {}
    for entry in config.keepalive:
        account = entry.account or home
        if only and account != only:
            continue
        detail = " · ".join(p for p in ("keepalive", entry.dir, account) if p)
        candidates.setdefault(entry.key, detail)
        if entry.name:
            candidates.setdefault(entry.name, f"keepalive {entry.key} · {entry.dir}")
    return [(v, d) for v, d in candidates.items() if v.startswith(incomplete)]


def dir_candidates(incomplete: str, home: Path | None = None) -> list[Candidate]:
    """The folders under `[new] code_dir` a bare `new DIR` name can resolve to, sorted.

    Empty for a word that is a path (`/`, `~` or `.`) or matches nothing there: the shell then
    completes ordinary paths. One directory listing, no git; hidden folders are left out, and so is
    a name that exists here, since `resolve_dir` would use that one instead.
    """
    if "/" in incomplete or incomplete.startswith(("~", ".")):
        return []
    home = Path.home() if home is None else home
    try:
        code_dir = expand(load_config(home).new.code_dir, home)
        entries = sorted(code_dir.iterdir())
    except (CcError, OSError):
        return []
    shown = str(code_dir)
    if code_dir.is_relative_to(home):
        shown = "~" + shown.removeprefix(str(home))
    return [
        (e.name, f"{shown}/{e.name}")
        for e in entries
        if e.name.startswith(incomplete)
        and not e.name.startswith(".")
        and e.is_dir()
        and not Path(e.name).exists()
    ]


# --- new ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pacing:
    """How long `new` waits for evidence, and how (tests pass a fake sleep and tiny waits)."""

    rc_wait: float | None = None  # None: `[new] rc_wait` from config
    find_wait: float = FIND_WAIT
    poll: float = 1.0
    sleep: Callable[[float], None] = time.sleep
    attach_wait: float = 15.0  # seconds for `claude attach` to draw a recognisable prompt
    confirm_wait: float = 10.0  # seconds for typed text to be accepted or queued
    stop_wait: float = 30.0  # seconds for a stopped session's process to be gone
    # A send into a session someone has open: the box must stay the same for `quiet` seconds, which
    # also gives their status line (one refresh a second) the time to show the claim.
    quiet: float = 2.0
    quiet_wait: float = 10.0
    key_wait: float = 3.0  # seconds for a key or a paste to show in the box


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
    # A worktree name, "auto" or "never" ("" too); None: `[new] worktree`. Keepalive, resume and
    # adopt leave it "": only a new session asked for by someone gets one by default (issue #30).
    worktree: str | None = ""
    trust: bool = True
    extra: tuple[str, ...] = ()
    account: str | None = None  # multi-account mode: `--account`
    pool: str | None = None  # multi-account mode: `--pool`
    force_settings: bool = False  # launch with --settings / --setting-sources anyway
    # A session's own launch options, passed as they are (`restart --fresh`): permission, model,
    # agent, effort and `extra` are then not added.
    options: tuple[str, ...] | None = None
    backend: str | None = None  # "bg" or "tmux"; None: `[new] backend` (issue #13)
    crew: sessions.Crew | None = None


@dataclass(frozen=True)
class NewResult:
    """What `cc new` reports (spec §4.3): started, RC pending or RC connected, with the evidence."""

    session: Session
    work_dir: Path
    debug_log: Path
    outcome: str  # "started" | "RC pending" | "RC connected" | STARTING
    link: str | None
    notes: tuple[str, ...]
    attach: list[str] | None  # argv to exec next, unless detached
    account: str = ""  # the account it runs on ("" with no [accounts])
    attach_env: dict[str, str] | None = None  # the exec's environment (None: inherit)
    attach_switch: bool = False  # `attach` is a tmux switch-client: run it, there is no child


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


def _record_started(paths: Paths, session: Session, account: str = "", chosen_by: str = "") -> None:
    """Make `session` managed: a bg record in sessions.json (0.7 appended to `started.json`)."""
    seen = sessions.Record(
        backend=sessions.BG,
        dir=session.cwd,
        name=session.name,
        account=account,
        chosen_by=chosen_by,
    )
    sessions.commit(paths, session.session_id, seen, keep_argv=True)


def _records_or_none(paths: Paths) -> dict[str, sessions.Record]:
    try:
        return sessions.read(paths)
    except SourceUnreadableError:
        return {}


def started_by_cc(paths: Paths, session: Session, home_account: str = "") -> bool:
    """Is this session managed by cc (its uuid in sessions.json, issue #13 §1)?

    In multi-account mode (`home_account` given) the record must also name the account the
    session is seen on (no `account` field: the home account), so a conversation cc started on
    one account and someone copied to another does not count. An unreadable file counts nothing.
    """
    return sessions.managed(
        _records_or_none(paths), session.session_id, session.account, home_account
    )


def recorded_accounts(paths: Paths, session: Session, home_account: str) -> set[str]:
    """The accounts sessions.json records for this conversation (no field: the home account)."""
    record = _records_or_none(paths).get(session.session_id) if session.session_id else None
    if record is None:
        return set()
    return set(record.conflict) or {record.owner(home_account)}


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


@dataclass(frozen=True)
class _Expected:
    """What `_find_started` looks for, besides the id `--bg` printed."""

    name: str
    session_id: str = ""  # the conversation being resumed, if any
    since: float = 0.0  # when `--bg` ran: a copy of a resumed conversation starts after it
    cwd: str = ""  # where it runs: a copy runs there too
    before: Session | None = None  # the job being resumed, as it was listed before the launch

    def matches(self, s: Session, short_id: str | None) -> bool:
        # By the id claude printed; else by the uuid being resumed; else by the name (unique
        # among live sessions before the start), so a concurrent launch's record is never taken.
        if short_id:
            return s.id == short_id
        if self.session_id:
            return s.session_id == self.session_id
        return s.name == self.name

    def is_copy(self, s: Session, short_id: str | None) -> bool:
        """Resuming by uuid, claude may bring the conversation back as a copy under a new id."""
        return (
            not short_id
            and bool(self.session_id)
            and s.session_id != self.session_id
            and s.background
            and s.live
            and bool(self.name)
            and s.name == self.name
            and s.cwd == self.cwd
            and (s.started_at_ms or 0) >= self.since * 1000 - 1000
        )


def _ended_at_once(claude: Claude, ended: Session, name: str) -> CcError:
    """The error for a session that ended as it started, with its last output."""
    tail = claude.run("logs", ended.id, timeout=10.0).stdout.strip()[-1500:]
    what = f"{ended.state.value} right after starting"
    return CcError(f"session {ended.id} ({name}) is {what}\n{tail}")


@dataclass
class _Seen:
    """What `_find_started` and the last look saw: the facts `start_outcome.decide` is given."""

    printed: str | None  # the job id `--bg` printed
    looks: list[Look] = field(default_factory=list)
    live: Session | None = None  # the session, once it runs (or a copy of a resumed one)
    listed: Session | None = None  # listed without a process
    ended: Session | None = None  # listed as failed or ended
    unread: CcError | None = None  # why a look could not read the list

    def add(self, look: Look, job: Session | None = None) -> None:
        self.looks.append(look)
        if look is Look.LIVE:
            self.live = job
        elif look is Look.NO_PROCESS:
            self.listed = job
        elif look is Look.ENDED:
            self.ended = job


SKIP_CAP = 3  # passes a wait skips between two listings at most, while nothing says it changed


@dataclass
class _Gate:
    """When a wait asks claude for its session list: a `claude agents` call is a whole process.

    A wait's passes are cheap reads of files and ps; the list is asked for on the first pass, again
    on the next, then every second, then at most every fourth pass, and at once whenever a `Wake`
    sign moved since the last listing. Counted in passes, never seconds, so a slow machine is
    asked no more often than a quick one. The listing alone still decides what a start was.
    """

    wake: process_file.Wake
    skip: int = 0  # passes still to skip after the last listing
    step: int = 0  # passes to skip after the next one
    waited: int = 0
    mark: tuple[int, ...] | None = None  # the wake's signature at the last listing

    def due(self) -> bool:
        """Whether this pass should ask; counts it as asked when it says yes."""
        sign = self.wake.signature()
        woken = self.mark is not None and sign != self.mark
        if self.mark is not None and not woken and self.waited < self.skip:
            self.waited += 1
            return False
        if woken:
            self.step = 0
        self.skip, self.step = self.step, min(2 * self.step + 1, SKIP_CAP)
        self.waited, self.mark = 0, sign
        return True

    def soon(self) -> None:
        """The listing asked for failed: ask again on the next pass."""
        self.skip = self.step = self.waited = 0


def _look_at(
    matched: list[Session], expected: _Expected, seen: _Seen, unread: CcError | None
) -> tuple[Look, Session | None]:
    """What one listing showed of the session being started, and the job it showed."""
    live = next((s for s in matched if s.live), None)
    if unread is not None:
        return Look.UNREADABLE, None
    if live is not None:
        return Look.LIVE, live
    if not matched:
        return Look.ABSENT, None
    job = matched[-1]
    if seen.printed and job == expected.before:  # a resume: the old job, nothing new yet
        return Look.UNCHANGED, job
    if seen.printed and job.state is State.DEAD:  # an id was printed: no process is not failed
        return Look.NO_PROCESS, job
    return Look.ENDED, job


def _find_started(
    ctx: Context,
    output: Output,
    expected: _Expected,
    pacing: Pacing,
    account: Account | None = None,
) -> _Seen:
    """Look for the session `--bg` just started, by the id it printed, by uuid, or by name.

    Only gathers: each look at the list is one `Look`, and `start_outcome.decide` says what they
    mean. An id claude printed is waited for longer (`SLOW_START`) unless a look showed it ended.
    Failing a live match once the wait is over, a live copy of the resumed conversation is the
    session: calling it a failure would leave it running unbound (#35).
    """
    match = BACKGROUNDED_RE.search(output.stdout)
    short_id = match["id"] if match else None
    seen = _Seen(short_id)
    began = time.monotonic()
    gate = _Gate(process_file.Wake(_account_dir(ctx, account), short_id or ""))
    found: list[Session] = []
    while True:
        slow = short_id and Look.ENDED not in seen.looks
        last = time.monotonic() + pacing.poll >= began + pacing.find_wait * (
            SLOW_START if slow else 1
        )
        if gate.due() or last:  # the pass that may end the wait always looks
            found, unread = _listing(ctx, account, started=bool(short_id))
            if unread is not None:
                gate.soon()
            seen.unread = unread or seen.unread
            matched = [s for s in found if expected.matches(s, short_id)]
            seen.add(*_look_at(matched, expected, seen, unread))
            if seen.live:
                return seen
        slow = short_id and Look.ENDED not in seen.looks
        if time.monotonic() >= began + pacing.find_wait * (SLOW_START if slow else 1):
            copies = [s for s in found if expected.is_copy(s, short_id)]
            if copies:
                seen.add(Look.LIVE, copies[0])
            return seen
        pacing.sleep(pacing.poll)


def _listing(
    ctx: Context, account: Account | None, *, started: bool
) -> tuple[list[Session], CcError | None]:
    """The background records, or none and why not.

    Once claude printed the session's id, a list that cannot be read is waited on, not a failed
    launch: it may come back.
    """
    try:
        found = read_account_sessions(ctx, account, include_all=True)
    except (SourceUnreadableError, ClaudeFailedError) as error:  # `claude agents` exiting non-zero
        if not started:  # nothing printed, nothing known: the listing is all there is
            raise
        return [], error
    return [s for s in found if s.background], None


def phone_link(ctx: Context, session: Session) -> str | None:
    """A running session's own Remote Control link; None while it has none (`process_file`)."""
    if session.pid is None:
        return None
    return process_file.phone_link(_claude_dir(ctx, session), session.pid, session.session_id)


def _claude_dir(ctx: Context, session: Session) -> Path:
    """The claude directory of the session's account: `~/.claude`, or the account's own."""
    return _account_dir(ctx, ctx.account(session.account))


def _account_dir(ctx: Context, account: Account | None) -> Path:
    """`account`'s claude directory (with no `[accounts]`: `Paths.claude_folder`)."""
    if account is None:
        return ctx.paths.claude_folder
    return accounts.claude_paths(ctx.config, account, ctx.paths.home).jobs.parent


def _listed_again(ctx: Context, session: Session, account: Account | None) -> Session:
    """A background session as claude lists it now; as it was when it is not listed."""
    listed = read_account_sessions(ctx, account, include_all=True)
    return next((s for s in listed if s.background and s.id == session.id), session)


@dataclass
class _LastLook:
    """What `_wait_for_rc` last knew of the session, for `_finish` not to ask claude again."""

    session: Session | None = None
    fresh: bool = False  # the final pass listed it, and the listing could be read


def _listed_with_end(
    ctx: Context, session: Session, account: Account | None
) -> tuple[Session, Session | None]:
    """The session as listed now, and it again if the listing says it is gone (else None)."""
    session = _listed_again(ctx, session, account)
    gone = not session.live and session.state is not State.DEAD
    return session, session if gone else None


def _wait_for_rc(
    ctx: Context, started: Started, pacing: Pacing, last: _LastLook | None = None
) -> tuple[str, str | None, list[str]]:
    """Spec §4.3: `RC connected` needs this launch's `state=connected` line AND its phone link.

    Each pass reads the debug log and the process file; claude's session list is read only while
    the session has no process, and then by the `_Gate`'s schedule, not on every pass.
    """
    session = started.session
    wait = ctx.config.new.rc_wait if pacing.rc_wait is None else pacing.rc_wait
    deadline = time.monotonic() + wait
    bridge: Bridge | None = None
    link: str | None = None
    unread = ""
    ended: Session | None = None  # what the last readable listing said, if the session is gone
    gate = _Gate(process_file.Wake(_account_dir(ctx, started.launch.account), session.id))
    # Each pass makes one listing (with its own timeout) at most, and none starts after the
    # deadline: the wait takes `rc_wait` plus one listing's timeout, never more.
    while True:
        listed = False
        # The session has started: a source that cannot be read now is waited on, then reported
        # as a note, never as a failed launch (a caller told that starts it a second time).
        try:
            if not session.live:  # it has no process yet: the link comes with one
                final = deadline - time.monotonic() <= pacing.poll  # the last pass always looks
                if gate.due() or final:
                    session, ended = _listed_with_end(ctx, session, started.launch.account)
                    listed = True
            bridge = read_bridge(started.debug_log, started.since)
            link = phone_link(ctx, session)
            unread = ""
        except (CcError, OSError) as error:
            unread = str(error)
            if not listed:
                gate.soon()
        last = last or _LastLook()  # (a caller that does not want it gets one nobody reads)
        last.session, last.fresh = session, listed and not unread
        if not unread and bridge is not None and bridge.state == CONNECTED and link:
            return "RC connected", link, []
        left = deadline - time.monotonic()
        if left <= 0 or (ended is not None and not unread):
            break
        pacing.sleep(min(pacing.poll, left))
        if time.monotonic() >= deadline:  # no listing starts after the deadline
            break
    if ended is not None:
        raise _ended_at_once(ctx.claude_for(started.launch.account), ended, started.launch.name)
    return _rc_pending(session, bridge, link, unread)


def _rc_pending(
    session: Session, bridge: Bridge | None, link: str | None, unread: str
) -> tuple[str, str | None, list[str]]:
    """The result of a wait that ended with Remote Control not connected, and why."""
    if unread:
        who = session.name or session.ref
        note = (
            f"could not check Remote Control: {unread}. {who} HAS started, so do not start it "
            f"again; `ccs ls` shows RC once it connects"
        )
        return "RC pending", None, [note]
    return "RC pending", link, [_rc_pending_note(bridge)]


def _rc_pending_note(bridge: Bridge | None) -> str:
    """Why Remote Control is not reported connected, from what the debug file said."""
    if bridge is not None and bridge.state == CONNECTED:
        return "bridge connected, but claude has not recorded the session's phone link yet"
    if bridge is not None and bridge.connected:
        return f"bridge connected then went {bridge.state}; not reporting connected"
    return "no `state=connected` in the debug log yet"


def _with_pane_attach(ctx: Context, result: NewResult) -> NewResult:
    """`result` with how to attach to its tmux session from here; a refusal becomes a note."""
    session = result.session
    try:
        target = _pane_attach(ctx, session.session_id, session.name or session.ref)
    except (CcError, OSError) as error:  # it has started: never a failed launch
        target = str(error)
    if isinstance(target, str):
        return replace(result, notes=(*result.notes, f"not attaching: {target}"))
    return replace(result, attach=target.argv, attach_env=target.env, attach_switch=target.switch)


def _live_names(ctx: Context) -> set[str]:
    """Names live sessions use, on every account that answers (a name is unique across them)."""
    if not ctx.multi:
        return {s.name for s in read_sessions(ctx, include_all=False) if s.live}
    sessions, _ = read_sessions_tolerant(ctx, include_all=False)
    return {s.name for s in sessions if s.live}


NO_ACCOUNTS = "--account/--pool need [accounts] in ~/.config/cc/config.toml"


@dataclass(frozen=True)
class AccountChoice:
    """The account a new conversation gets, why, and the notes `new` prints about it."""

    account: Account | None  # None: no [accounts]
    chosen_by: str = ""
    notes: tuple[str, ...] = ()
    explain: tuple[str, ...] = ()


def check_account(name: str, home: Path | None = None) -> None:
    """Refuse a root `--account NAME` in `new --account`'s words; no launch check."""
    config = load_config(Path.home() if home is None else home)
    if config.accounts is None:
        raise CcError(NO_ACCOUNTS)
    accounts.get(config, name)


def _gate(ctx: Context, account: Account) -> accounts.Gate:
    return accounts.Gate(ctx.config, ctx.paths, ctx.claude_for(account))


def _quota_notes(pool: str, chosen: str, ranking: quota.Ranking) -> list[str]:
    """What the start says about a pool that chooses by quota: the note, and the reason."""
    lines = [f"pool {pool}: {ranking.note}"] if ranking.note and ranking.order else []
    if not (ranking.decided and (why := ranking.reason_of(chosen))):
        return lines
    if ranking.is_passed_over(chosen):
        used = why.removesuffix(", passed over")
        lines.append(f"pool {pool}: chose {chosen}: no better account could be used; its {used}")
    else:
        lines.append(f"pool {pool}: chose {chosen} by quota ({why})")
    return lines


def _quota_order(ranking: quota.Ranking | None) -> list[str]:
    """The `--explain` line with every account's reason, in the order a start would try them."""
    if ranking is None or not ranking.reasons:
        return []
    return ["quota order: " + "; ".join(f"{r.account} ({r.text})" for r in ranking.reasons)]


def choose_account(
    ctx: Context, request: NewRequest, work_dir: Path, *, by_usage: bool = True
) -> AccountChoice:
    """Issue #14 §5: which account a new conversation in `work_dir` runs on, identity-checked.

    With no `[accounts]` nothing is read (no `.cc.toml`, no override) and `--account` is refused.
    """
    if not ctx.multi:
        if request.account or request.pool:
            raise CcError(NO_ACCOUNTS)
        return AccountChoice(None)
    problem = accounts.settings_problem(request.extra, force=request.force_settings)
    if problem:
        raise CcError(problem)
    selection = accounts.select(
        ctx.config, ctx.paths, work_dir, account=request.account, pool=request.pool
    )
    choice = selection.choice
    limit = accounts.table(ctx.config).limit_percent
    unused = usage.Status(usage.Kind.UNKNOWN)  # `ccs claude` allocates as it always did

    def usage_of(name: str) -> usage.Status:
        return usage.status(ctx.paths.state_dir, name, limit=limit) if by_usage else unused

    ranking = (
        accounts.quota_ranking(
            ctx.config,
            choice.target,
            usage_of,
            lambda name: usage.evidence_of(ctx.paths.state_dir, name),
            datetime.now(UTC),
        )
        if by_usage
        else None
    )
    account, notes = accounts.allocate(
        ctx.config,
        choice.target,
        lambda a: accounts.check_launch(_gate(ctx, a), a, work_dir),
        usage_of,
        ranking,
    )
    why = ranking.reason_of(account.name) if ranking else ""
    if ranking is not None and ranking.is_passed_over(account.name):
        why = f"no better account could be used; its {why.removesuffix(', passed over')}"
    if ranking is not None:
        notes = [*notes, *_quota_notes(choice.target, account.name, ranking)]
    pool = accounts.table(ctx.config).pool(choice.target) is not None
    chosen_by = f"pool:{choice.target}+{choice.chosen_by}" if pool else choice.chosen_by
    outranked = [c.describe() for c in selection.outranked if c.chosen_by != "default"]
    line = f"account: {account.name} ({choice.describe()}"
    line += f"; outranked {', '.join(outranked)})" if outranked else ")"
    return AccountChoice(
        account,
        chosen_by,
        (*notes, line),
        (
            *selection.explain(),
            *notes,
            *_quota_order(ranking),
            f"launches on: {account.name}" + (f" ({why})" if why else ""),
        ),
    )


@dataclass(frozen=True)
class CrewSpawnRequest:
    task: str
    name: str = ""
    done_when: str = ""
    context: str = ""
    deliver: str = ""
    workspace: Literal["parent", "worktree", "dir"] = "parent"
    base_ref: str = ""
    directory: str = ""
    permission: str | None = None
    model: str | None = None
    effort: str | None = None
    agent: str | None = None
    independent: bool = False
    account: str = ""  # the owner's choice; a child of a session runs on its parent's account


UNIDENTIFIED_SPAWNER = "cannot identify the calling session; refusing to spawn"


@dataclass(frozen=True)
class CrewSpawnResult:
    started: NewResult
    crew: dict[str, object]


def crew_spawn(
    ctx: Context, caller: Caller | Callable[[], Caller], request: CrewSpawnRequest
) -> CrewSpawnResult:
    """Start a delegated session and record its outcome in the crew audit."""
    event: dict[str, object] = {
        "at": sessions.now_iso(),
        "kind": "spawn",
        "parent": None if callable(caller) else caller.uuid,
        "child": None,
        "depth": 1,
        "workspace": request.workspace,
        "permission": request.permission,
        "ok": False,
    }
    try:
        if callable(caller):
            caller = caller()
            event["parent"] = caller.uuid
        with contextlib.ExitStack() as locks:
            locks.enter_context(keepalive.crew_lifecycle_lock(ctx.paths))
            locks.enter_context(keepalive.creation_lock(ctx.paths))
            # Released once the child is recorded: the finish waits for Remote Control.
            result = _crew_spawn(ctx, caller, request, event, locks.close)
    except CcError as error:
        event["error"] = str(error)
        raise_audited(error, lambda: events.append(ctx.paths, event))
    try:
        events.append(ctx.paths, event)
    except CcError as error:
        message = f"audit persistence failed: {error}; inspect the worker before retrying"
        result.crew["partial_success"] = message
        result = replace(
            result, started=replace(result.started, notes=(*result.started.notes, message))
        )
    return result


def _crew_parent(
    ctx: Context, caller: Caller, event: dict[str, object] | None = None
) -> tuple[dict[str, sessions.Record], sessions.Record | None, Session | None, int]:
    records = sessions.read(ctx.paths)
    record = _record_of(ctx, caller.uuid, "caller") if caller.uuid else None
    depth = (record.crew.depth if record and record.crew else 0) + 1
    if event is not None:
        event["depth"] = depth
    if depth > ctx.config.crew.max_depth:
        msg = (
            f"crew depth {depth} exceeds max_depth {ctx.config.crew.max_depth}; "
            "choose a shallower parent"
        )
        raise CcError(msg)
    if not caller.uuid:
        if caller.origin != "cli":
            # Fail closed: with no parent there is no permission ceiling, so only the CLI
            # command (the owner at a terminal) may spawn without one.
            raise CcError(UNIDENTIFIED_SPAWNER)
        return records, record, None, depth
    listed = read_sessions(ctx, include_all=True)
    children = {
        key
        for key, child in records.items()
        if not child.conflict and child.crew and child.crew.parent == caller.uuid
    }
    count = len(
        {
            s.session_id
            for s in listed
            if s.session_id in children
            and (
                (s.live and s.state != State.STOPPED)
                or settled_state(ctx, s, records) is State.STARTING
            )
        }
        | {key for key in children if _launch_noted(records[key])}
    )
    if count >= ctx.config.crew.max_children:
        msg = (
            f"crew has {count} live children (max_children {ctx.config.crew.max_children}); "
            "stop a child first"
        )
        raise CcError(msg)
    matches = [
        s for s in listed if s.session_id == caller.uuid and s.live and s.state != State.STOPPED
    ]
    if caller.session is not None:
        matches = [
            s
            for s in matches
            if s.pid == caller.session.pid
            and s.account == caller.session.account
            and s.id == caller.session.id
        ]
    if len(matches) != 1:
        msg = "cannot uniquely identify the live caller session; repair its listing and retry"
        raise CcError(msg)
    parent = matches[0]
    session_account(ctx, parent)
    return records, record, parent, depth


def fixed_claude_dir(ctx: Context, account: Account | None, what: str) -> Path:
    """The Claude folder a security decision (`what`) may read: never a caller's own choice.

    With `[accounts]` it is the account's folder. With none it is `~/.claude`, and a caller whose
    environment sets a usable `CLAUDE_CONFIG_DIR` is refused, whatever folder it names: a
    session could otherwise point the variable at a folder with looser settings, no settings, or
    forged job and transcript files,
    and the check would read the caller's folder in place of the owner's. (Tying the policy to the
    folder a session was launched with is a possible follow-up, not built.)
    """
    if account is not None or ctx.config.accounts is not None:
        return accounts.claude_paths(ctx.config, account, ctx.paths.home).dir
    fixed = ctx.paths.home / ".claude"
    if ctx.paths.claude_from_env:  # even when it names `~/.claude` itself, spelt any way
        msg = (
            f"CLAUDE_CONFIG_DIR is set (to {ctx.paths.claude_folder}), and {what} is refused "
            f"whenever it is set, even when it names {fixed}: it cannot be tied to the folder "
            f"this session was launched with. Unset CLAUDE_CONFIG_DIR for the ccs or MCP server "
            f"that runs this (a server reads the variable from the environment it was started "
            f"in), or configure [accounts]"
        )
        raise CcError(msg)
    return fixed


def policy_settings(ctx: Context, parent: Session) -> Path:
    """The `settings.json` the crew permission checks read (`fixed_claude_dir`)."""
    folder = fixed_claude_dir(ctx, ctx.account(parent.account), "the crew permission check")
    return folder / "settings.json"


def crew_ceiling(ctx: Context, parent: Session, requested: str | None) -> tuple[str, str]:
    """Resolve a session's effective crew permission ceiling."""
    settings = policy_settings(ctx, parent)
    saved = saved_options(ctx, parent)
    if saved.settings_override:
        msg = "parent uses alternate settings; cannot establish permission ceiling; remove override"
        raise CcError(msg)
    if saved.permission in {"", "settings"} and parent.cwd:
        directory = Path(parent.cwd).expanduser()
        if any(
            (folder / ".claude" / filename).exists()
            for folder in (directory, *directory.parents)
            for filename in ("settings.json", "settings.local.json")
        ):
            msg = (
                "parent uses project settings; cannot establish permission ceiling; "
                "set an explicit permission mode"
            )
            raise CcError(msg)
    return permissions.ceiling(saved.permission, requested, settings)


def _crew_account(parent: Session | None, request: CrewSpawnRequest) -> str:
    """A child runs on its parent's account; the owner's on the one asked for ("": the rules)."""
    if parent is None:
        return request.account
    if request.account not in ("", parent.account):
        msg = f"a crew child runs on its parent's account ({parent.account}), not {request.account}"
        raise CcError(msg)
    return parent.account


def _crew_spawn(
    ctx: Context,
    caller: Caller,
    request: CrewSpawnRequest,
    event: dict[str, object],
    release: Callable[[], None],
) -> CrewSpawnResult:
    _records, parent_record, parent, depth = _crew_parent(ctx, caller, event)
    event["depth"] = depth
    account = _crew_account(parent, request)
    mode = request.permission if request.permission is not None else ctx.config.new.permission
    notes: list[str] = []
    if parent:
        mode, note = crew_ceiling(ctx, parent, request.permission)
        if note:
            notes.append(note)
    event["permission"] = mode
    parent_dir = parent_record.dir if parent_record else parent.cwd if parent else ""
    target = Path(parent_dir or ctx.config.new.detached_default_dir).expanduser()
    name = unique_name(request.name or default_name(target), _live_names(ctx))
    branch = ""
    if request.workspace == "dir":
        if not request.directory:
            msg = "workspace dir requires --dir/directory; provide a directory"
            raise CcError(msg)
        target = Path(request.directory).expanduser().resolve()
        if not target.is_dir():
            msg = f"workspace directory {target} does not exist; provide an existing directory"
            raise CcError(msg)
    elif request.workspace == "worktree":
        tree = workspace.create(target, name, request.base_ref or ctx.config.crew.base_ref)
        target, branch = tree.path, tree.branch
        notes.extend(tree.notes)
    elif request.workspace != "parent":
        msg = "invalid workspace; choose parent, worktree or dir"
        raise CcError(msg)
    text = brief.Brief(
        parent=(parent_record.name if parent_record else parent.name if parent else "owner")
        or "owner",
        parent_uuid=caller.uuid or "owner",
        child=name,
        depth=depth,
        max_depth=ctx.config.crew.max_depth,
        task=request.task,
        workspace=target,
        branch=branch or worktrees.git(target, "branch", "--show-current") or "",
        done_when=request.done_when,
        deliver=request.deliver,
        context=request.context,
    ).render()
    crew = sessions.Crew(
        caller.uuid,
        "session" if parent else "cli",
        depth,
        request.independent,
        sessions.now_iso(),
        request.task,
    )
    events.validate(ctx.paths)
    brief.validate(ctx.paths)
    result = new_session_held(
        ctx,
        NewRequest(
            dir=str(target),
            prompt=text,
            name=name,
            detach=True,
            worktree="never",
            trust=False,
            permission=mode,
            model=request.model,
            effort=request.effort,
            agent=request.agent,
            account=account or None,
            crew=crew,
            backend=sessions.BG,
        ),
        launched=release,
    )
    event["child"] = result.session.session_id
    path: Path | None = None
    failure = ""
    try:
        path = brief.write(ctx.paths, result.session.session_id, text)
    except CcError as error:
        failure = f"brief persistence failed: {error}; inspect the worker before retrying"
        notes.append(failure)
        event["error"] = failure
    result = replace(result, notes=(*notes, *result.notes))
    event["ok"] = not failure
    info: dict[str, object] = {
        "parent": caller.uuid,
        "depth": depth,
        "independent": request.independent,
        "workspace": request.workspace,
        "brief_path": str(path) if path else None,
    }
    if failure:
        info["partial_success"] = failure
    return CrewSpawnResult(result, info)


def new_session(ctx: Context, request: NewRequest, pacing: Pacing = Pacing()) -> NewResult:
    """Start a background session (`claude --bg --remote-control --name …`) and say how it went.

    The name is picked under the creation lock, held until the session is recorded, so two
    `new`s in one folder never take the same name. The RC evidence is gathered after it.

    Raises:
        CcError: a refused argument, an untrusted directory, or claude failing to start it.
    """
    with keepalive.creation_lock(ctx.paths):
        launch, notes = _plan_new(ctx, request, unique=True)
        started = _launch(ctx, launch, notes, pacing)
    return _finish(ctx, started, pacing)


def new_session_held(
    ctx: Context,
    request: NewRequest,
    pacing: Pacing = Pacing(),
    launched: Callable[[], None] = lambda: None,
) -> NewResult:
    """`new_session` for a caller holding a lifecycle lock (`restart --fresh`, the supervisor).

    It never takes the creation lock (issue #13 §4: creation, then uuid, never the other way),
    and keeps `request.name` as it is: the caller is replacing the session that had it.
    `launched` is called once the session is recorded, before the wait for Remote Control.
    """
    launch, notes = _plan_new(ctx, request, unique=False)
    started = _launch(ctx, launch, notes, pacing)
    launched()
    return _finish(ctx, started, pacing)


def _launch_target(ctx: Context, request: NewRequest) -> str:
    cfg = ctx.config.new
    return request.dir or (cfg.detached_default_dir if request.detach else ".")


def launch_dir(ctx: Context, request: NewRequest) -> Path:
    """The folder a launch of `request` runs in: `_plan_new`'s own lookup, nothing created.

    Raises:
        CcError: the folder does not exist (the launch would be refused as well), or is a
            repository the launch would first have to clone: clone it before restarting.
    """
    code_dir = expand(ctx.config.new.code_dir, ctx.paths.home)
    return resolve_dir(_launch_target(ctx, request), code_dir, create=False, clone=False)[0]


def check_replacement_account(ctx: Context, session: Session, request: NewRequest) -> None:
    """`check_session_account` for the replacement `request` starts, in the folder it will use.

    The folder is looked up only with accounts: without them there is no gate to feed.
    """
    if ctx.account(session.account) is not None:
        check_session_account(ctx, session, launch_dir(ctx, request))


def _plan_new(ctx: Context, request: NewRequest, *, unique: bool) -> tuple[Launch, list[str]]:
    cfg = ctx.config.new
    work_dir, notes = resolve_dir(
        _launch_target(ctx, request),
        expand(cfg.code_dir, ctx.paths.home),
        create=request.create_dir,
    )
    chosen = choose_account(ctx, request, work_dir)
    notes.extend(chosen.notes)
    trust_note = ensure_trusted(
        work_dir,
        ctx.paths_for(chosen.account),
        approve_now=request.trust,
        auto=ctx.config.trust.auto,
    )
    if trust_note:
        notes.append(trust_note)
    base = request.name or default_name(work_dir)
    name = unique_name(base, _live_names(ctx)) if unique else base
    tree = _worktree_plan(ctx, request, work_dir, name)
    if tree.name:
        notes.append(f"worktree: {tree.path or tree.name} ({tree.reason})")
    pending = _pending_debug_file(ctx)
    built = _new_argv(ctx, replace(request, worktree=tree.name), name, pending)
    backend = _backend_for(ctx, request, notes)
    args, options = built.build(), built.options()
    if request.crew and ctx.config.crew.approval_hook:
        child = mint_uuid()
        settings_path = approvals.settings_file(ctx, child)
        args = ("--session-id", child, "--settings", settings_path, *args)
        options = (*options, "--settings", settings_path)
    launch = Launch(
        work_dir=work_dir,
        name=name,
        args=args,
        options=options,
        pending=pending if backend == sessions.BG else None,
        account=chosen.account,
        chosen_by=chosen.chosen_by,
        detach=request.detach,
        checked=True,
        crew=request.crew,
        backend=backend,
        worktree=tree.name or "",
        prompt=request.prompt,
    )
    return launch, notes


def _backend_for(ctx: Context, request: NewRequest, notes: list[str]) -> str:
    """`--tmux`/`--bg`, else `[new] backend`; the config's tmux falls back to bg without tmux."""
    backend = request.backend or ctx.config.new.backend
    if backend not in sessions.BACKENDS:
        msg = f"backend {backend!r} is not one of {', '.join(sessions.BACKENDS)}"
        raise CcError(msg)
    if backend == sessions.TMUX and shutil.which("tmux") is None:
        if request.backend:
            msg = "--tmux needs tmux on PATH; `--bg` starts it in the background instead"
            raise CcError(msg)
        notes.append("no tmux on PATH: starting it in the background (bg) instead")
        return sessions.BG
    return backend


def explain_new(ctx: Context, request: NewRequest) -> list[str]:
    """`cc new --explain`: which rule picks the account, what it outranked; nothing is started."""
    cfg = ctx.config.new
    target = request.dir or (cfg.detached_default_dir if request.detach else ".")
    work_dir, _ = resolve_dir(target, expand(cfg.code_dir, ctx.paths.home), create=False)
    name = unique_name(request.name or default_name(work_dir), _live_names(ctx))
    tree = _worktree_plan(ctx, request, work_dir, name)
    where = f"{tree.name} at {tree.path or '?'} ({tree.reason})" if tree.name else tree.reason
    if not ctx.multi:
        lines = ["no [accounts] configured: every session runs on the one Claude login"]
    else:
        lines = list(choose_account(ctx, request, work_dir).explain)
    return [*lines, f"worktree: {where}"]


def _worktree_plan(ctx: Context, request: NewRequest, work_dir: Path, name: str) -> worktrees.Plan:
    """Issue #30: whether `new` passes `--worktree`, and the name; `None` asks `[new] worktree`."""
    wanted = ctx.config.new.worktree if request.worktree is None else request.worktree
    return worktrees.plan(work_dir, wanted or worktrees.NEVER, name)


# --- the lifecycle primitives (issue #13 §2, §4) --------------------------------------------------


class Where(StrEnum):
    """Where `observe` found a conversation running."""

    BG = "bg"
    TMUX = "tmux"
    EXTERNAL = "external"
    STOPPED = "stopped"
    UNKNOWN = "cannot tell"


RUNNING = frozenset({Where.BG, Where.TMUX, Where.EXTERNAL})


@dataclass(frozen=True)
class Observed:
    """What `observe` read about one conversation, fresh from the sources that own the answer."""

    uuid: str
    where: Where
    live: Session | None = None  # the record of its running process
    job: Session | None = None  # its background record, live or ended (what a bare resume uses)
    why: str = ""  # cannot tell: the source that did not answer
    problem: str = ""  # two live processes, or seen on another account: every lifecycle refuses
    pane: tmux.Pane | None = None  # its cc pane on the agents server, live or dead
    started: str | None = None  # when `live`'s process started, as `ps` read it just now

    @property
    def running(self) -> bool:
        return self.where in RUNNING

    def refuse_unsure(self, who: str) -> None:
        """Raise unless the answer can be acted on: never on a problem or a cannot-tell."""
        if self.problem:
            msg = f"{who}: {self.problem}; cc refuses to act on it (`ccs doctor`)"
            raise CcError(msg)
        if self.where is Where.UNKNOWN:
            msg = f"cannot tell whether {who} is running ({self.why}); `ccs ls` when it answers"
            raise SourceUnreadableError(msg)


def _account_records(
    ctx: Context, uuid: str, account: Account | None
) -> tuple[list[Session], list[str]] | str:
    """`uuid`'s records on `account`, and the other accounts it is seen on; or why not readable."""
    mine = account.name if account else ""
    if not ctx.multi:
        try:
            found = read_sessions(ctx, include_all=True)
        except CcError as error:
            return str(error)
        return [s for s in found if s.session_id == uuid], []
    found, unreadable = read_sessions_tolerant(ctx, include_all=True)
    if mine in unreadable:
        return f"{mine}: {unreadable[mine]}"
    records = [s for s in found if s.session_id == uuid]
    elsewhere = sorted({s.account for s in records if s.account != mine})
    return [s for s in records if s.account == mine], elsewhere


def observe(ctx: Context, uuid: str, account: Account | None = None) -> Observed:
    """Where `uuid` runs now (issue #13 §2): on bg, outside cc, stopped, or cannot tell.

    Read fresh from the account's `claude agents --json --all` and `ps`, never from sessions.json.
    A record is live only when `ps` shows its pid. With `[accounts]` the uuid's own account
    decides: unreadable there is "cannot tell" even when the others answered, and the uuid seen on
    another account too is a problem.
    """
    read = _account_records(ctx, uuid, account)
    if isinstance(read, str):
        return Observed(uuid, Where.UNKNOWN, why=read)
    records, elsewhere = read
    jobs_ = sorted(
        (s for s in records if s.background),
        key=lambda s: (not s.live, -(s.started_at_ms or 0)),
    )
    job = jobs_[0] if jobs_ else None
    try:
        # One `ps` per pid: its start time is the proof it still runs, and what a stop later
        # waits on, so the stop does not read it a second time.
        starts = {s.pid: process_tree.started_at(s.pid) for s in records if s.pid is not None}
        live = [s for s in records if s.pid is not None and starts[s.pid] is not None]
        panes = agents_server(ctx).panes() or ()
    except SourceUnreadableError as error:
        return Observed(uuid, Where.UNKNOWN, job=job, why=str(error))
    mine = [p for p in panes if p.session == tmux.session_name(uuid)]
    # Its pane is in the tmux session named for it. The `@agents_uuid` tag only breaks a tie: a
    # `ccs new` run from inside a pane of the server once left the new pane untagged (issue #117).
    pane = min(mine, key=lambda p: (p.dead, p.uuid != uuid), default=None)
    problems: list[str] = []
    if elsewhere:
        problems.append(f"it is also seen on {', '.join(elsewhere)}")
    if len(live) > 1:
        pids = ", ".join(str(s.pid) for s in live)
        problems.append(f"{len(live)} processes run this one conversation (pids {pids})")
    problem = "; ".join(problems)
    if not live:
        if pane is not None and not pane.dead:
            # A cc pane runs, but no claude has registered for it: starting, or cannot tell. Never
            # "stopped", which would let a second process start (issue #13, triage finding 1).
            why = (
                f"pane {pane.id} on tmux {agents_server(ctx).name} runs but claude lists no record"
            )
            return Observed(uuid, Where.UNKNOWN, job=job, why=why, pane=pane)
        return Observed(uuid, Where.STOPPED, job=job, problem=problem, pane=pane)
    first = live[0]
    if first.background:
        where = Where.BG
    elif any(p.pid == first.pid and not p.dead for p in mine):
        where = Where.TMUX
    else:
        where = Where.EXTERNAL
    started = starts[first.pid] if first.pid is not None else None
    return Observed(uuid, where, live=first, job=job, problem=problem, pane=pane, started=started)


def agents_server(ctx: Context) -> tmux.Server:
    """The one tmux server tmux-backed sessions run in (`[tmux] socket`, every account)."""
    return tmux.Server.named(ctx.config.tmux.socket, ctx.tmux_dir)


def _wait_job_stopped(
    ctx: Context, account: Account | None, job: Session, started: str | None, pacing: Pacing
) -> None:
    """After `claude stop`: its pid is gone from `ps` AND claude lists no pid for it (fail closed).

    `claude stop` returns before the process has exited; a resume in that window makes claude
    start a copy (issue #35), so nothing is started until both say it is gone.
    """
    who = job.name or job.ref
    if job.pid is not None and not process_tree.wait_gone(
        job.pid, started, wait=pacing.stop_wait, sleep=pacing.sleep
    ):
        msg = (
            f"`claude stop {job.id}` returned, but pid {job.pid} still runs after "
            f"{pacing.stop_wait:g} s: cannot verify {who} stopped"
        )
        raise NotConfirmedError(msg)
    deadline = time.monotonic() + pacing.stop_wait
    while True:
        listed = read_account_sessions(ctx, account, include_all=True)
        if not any(s.pid is not None for s in listed if s.id == job.id):
            return
        if time.monotonic() >= deadline:
            msg = f"claude still lists a process for {who} after `claude stop`: cannot verify it"
            raise NotConfirmedError(msg)
        pacing.sleep(pacing.poll)


def _stop_job(
    ctx: Context,
    account: Account | None,
    job: Session,
    pacing: Pacing,
    seen: str | None = None,
) -> None:
    """`claude stop <id>` on the account's claude, then wait until it is verifiably gone.

    `seen` is the process's start time as a read a moment ago (`Observed.started`) gave it: the
    same proof, not read again.
    """
    started = seen
    if started is None and job.pid is not None:
        started = process_tree.started_at(job.pid)
    ctx.claude_for(account).stop(job.id)
    _wait_job_stopped(ctx, account, job, started, pacing)


def _is_starting(job: Session | None, record: sessions.Record | None) -> bool:
    return job is not None and effective_state(job, record).state is State.STARTING


def _stop_starting(
    ctx: Context, seen: Observed, account: Account | None, who: str, pacing: Pacing
) -> Observed:
    """Ask claude to stop a session with no process yet, and observe what became of it.

    Either it has a process by now, for the caller to stop as any other, or claude's own record
    says that it ended (read twice: it was stopped, and nothing brought it up since).

    Raises:
        NotConfirmedError: claude's record said neither in time.
    """
    job = seen.job
    if job is None:
        return seen
    ctx.claude_for(account).stop(job.id)
    deadline = time.monotonic() + pacing.stop_wait
    ended = 0
    while ended < ENDED_READS:
        if time.monotonic() >= deadline:
            msg = (
                f"{who} was still starting, with no process to stop: claude was asked to stop "
                f"{job.id}, but does not list it as stopped. Look for it in `ccs ls`, and stop it "
                f"again if it came up"
            )
            raise NotConfirmedError(msg)
        pacing.sleep(pacing.poll)
        seen = observe(ctx, seen.uuid, account)
        seen.refuse_unsure(who)
        if seen.running:
            return seen
        over = seen.job is not None and seen.job.state in {State.STOPPED, State.FAILED}
        ended = ended + 1 if over else 0
    return seen


ENDED_READS = 2


def stop_held(
    ctx: Context,
    uuid: str,
    account: Account | None,
    pacing: Pacing = Pacing(),
    *,
    job: str = "",
    pid: int | None = None,
) -> str:
    """`stop(uuid)` (issue #13 §4) for a caller holding the uuid's lock; returns the evidence.

    With `job`, only that job is stopped: the one the conversation runs as now must be it. With
    `pid` (a job without an id, a tmux pane), only that process.

    On bg: `claude stop` with the account's claude, then the pid gone and no pid listed. Outside
    cc: refused (that is `adopt`). Stopped: nothing to do. Cannot tell: refused.
    """
    seen = observe(ctx, uuid, account)
    shown = seen.live or seen.job
    who = (shown.name or shown.ref) if shown else uuid
    record = _record_of(ctx, uuid, who)  # unreadable or a conflict: refused
    seen.refuse_unsure(who)
    if job and shown is not None and shown.id != job:
        msg = f"not stopping {who}: it now runs as job {shown.id}, not the chosen {job}"
        raise CcError(msg)
    if seen.where is Where.STOPPED and _is_starting(seen.job, record):
        starting = seen.job
        seen = _stop_starting(ctx, seen, account, who, pacing)
        if not seen.running and starting is not None:
            _mark_stopped(ctx, uuid, starting, who)
            return f"stopped {who} ({starting.id}) before it had a process"
    if seen.where is Where.STOPPED or seen.live is None:
        if seen.pane is not None and seen.pane.dead:  # a crashed claude's kept pane: cleared
            agents_server(ctx).kill_if_dead(seen.pane.id)
            return f"{who} was not running; removed its dead pane {seen.pane.id}"
        return f"{who} was not running"
    live = seen.live
    if job and live.id != job:  # a job that came up while a starting one was being stopped
        msg = f"not stopping {who}: it now runs as job {live.id}, not the chosen {job}"
        raise CcError(msg)
    if pid is not None and live.pid != pid:
        msg = f"not stopping {who}: it was replaced since it was chosen (pid {live.pid}, not {pid})"
        raise CcError(msg)
    if seen.where is Where.EXTERNAL:
        msg = f"{who} runs outside cc (pid {live.pid}); stop it where it runs, or `ccs adopt` it"
        raise CcError(msg)
    if seen.where is Where.TMUX:
        return _stop_pane(ctx, live, seen.pane, who, pacing)
    _stop_job(ctx, account, live, pacing, seen.started)
    _mark_stopped(ctx, uuid, live, who)
    return f"stopped {who} ({live.id}): pid {live.pid} is gone"


def _mark_stopped(ctx: Context, uuid: str, job: Session, who: str) -> None:
    def mark(record: sessions.Record | None) -> sessions.Record | None:
        if record is None:
            return None
        return replace(record, stopped_job=job.id, starting_since="", unconfirmed="")

    try:
        sessions.update(ctx.paths, uuid, mark)
    except OSError as error:
        msg = f"{who} stopped but recording the stop failed: {error}"
        raise CcError(msg) from error


def _stop_pane(
    ctx: Context, live: Session, pane: tmux.Pane | None, who: str, pacing: Pacing
) -> str:
    """Issue #13 §3 Stop: signal exactly claude's pid, wait until it is gone, then its dead pane.

    SIGCONT first wakes a claude suspended by Ctrl+Z. The pane is removed only if it is still
    dead when tmux evaluates it; the session closes with its last pane; the user's panes stay.
    """
    pid = live.pid or 0
    started = process_tree.started_at(pid)
    ended = "already gone" if started is None else stop_process(pid, started, sleep=pacing.sleep)
    server = agents_server(ctx)
    if pane is not None and any(p.id == pane.id for p in server.panes() or ()):
        server.kill_if_dead(pane.id)
    _end_note(ctx, live.session_id)
    return f"stopped {who} (tmux {tmux.session_name(live.session_id)}): pid {pid} {ended}"


@dataclass(frozen=True)
class Launch:
    """One start of one conversation, as its caller planned it (issue #13 §4 `start`)."""

    work_dir: Path
    name: str
    args: tuple[str, ...]  # after `claude --bg`, for a launch that passes its options
    options: tuple[str, ...]  # what the record keeps (`sessions.Record.argv`)
    pending: Path | None  # the debug file `args` names, until the conversation id is known
    account: Account | None = None
    uuid: str = ""  # the conversation resumed; "" starts a new one
    fork: bool = False  # resume `uuid` as a NEW conversation (`--fork-session`)
    chosen_by: str = ""
    detach: bool = False
    checked: bool = False  # the caller ran the identity check for this very launch
    backend: str = sessions.BG
    worktree: str = ""  # `--worktree NAME` for a new tmux session (bg has it in `args`)
    prompt: str = ""  # the first message, for a new tmux session (bg has it in `args`)
    crew: sessions.Crew | None = None


@dataclass(frozen=True)
class Started:
    """What `_launch` started, for `_finish` to gather the RC evidence on."""

    launch: Launch
    session: Session
    debug_log: Path
    since: float
    notes: tuple[str, ...]
    pane: str = ""  # tmux: the pane claude runs in


def _check_keepalive_backend(ctx: Context, launch: Launch) -> None:
    """A conversation a keepalive entry is bound to only ever runs on bg (issue #13 §6)."""
    if launch.backend == sessions.BG:
        return
    for key, binding in keepalive.read_bindings(ctx.paths).items():
        if binding.session_id == launch.uuid:
            msg = f"{launch.name or launch.uuid} is the keepalive session {key!r}: it runs on bg"
            raise CcError(msg)


def _not_running(ctx: Context, launch: Launch, seen: Observed | None) -> Observed:
    """The conversation, observed (again) under its lock: refused unless verifiably stopped."""
    who = launch.name or launch.uuid
    seen = seen or observe(ctx, launch.uuid, launch.account)
    seen.refuse_unsure(who)
    if seen.running:
        msg = (
            f"{who} is already running ({seen.where.value}); "
            f"cc never starts a second process for one conversation"
        )
        raise CcError(msg)
    _check_keepalive_backend(ctx, launch)
    return seen


def _launch(
    ctx: Context, launch: Launch, notes: list[str], pacing: Pacing, seen: Observed | None = None
) -> Started:
    """`start` (issue #13 §4): checked, launched, validated and recorded.

    For a resume the caller holds the uuid's lock, and the uuid must be verifiably not running
    anywhere: this is where "one process per conversation" is enforced, for every caller. A
    conversation with a job is resumed bare (`--resume <uuid>` alone): its saved options are kept,
    and claude's copy rule cannot fire. A launch that comes back as another conversation is a
    copy: it is stopped, nothing is recorded for it, and the error names both.
    """
    notes = list(notes)
    who = launch.name or launch.uuid
    resuming = bool(launch.uuid) and not launch.fork
    args, pending = launch.args, launch.pending
    sessions.read(ctx.paths)  # unreadable: refused before anything starts (issue #13 §1)
    if resuming:
        seen = _not_running(ctx, launch, seen)
        if seen.job is not None and launch.backend == sessions.BG:
            args, pending = ("--resume", launch.uuid), None
    if launch.account is not None and not launch.checked:
        accounts.check_launch(_gate(ctx, launch.account), launch.account, launch.work_dir)
    _note_launch(launch, seen, resuming=resuming)
    if launch.backend == sessions.TMUX:
        return _launch_tmux(ctx, launch, notes, pacing, seen)
    claude = ctx.claude_for(launch.account)
    since = time.time()
    start_guard.note_bg_asked()
    output = claude.start_background(args, launch.work_dir)
    printed = BACKGROUNDED_RE.search(output.stdout)
    start_guard.note_job(printed["id"] if printed else "")
    running = _Running(launch, output, since, seen.job if seen else None, pending is None)
    session = _await_start(ctx, running, notes, pacing)
    start_guard.note_job(session.id, session)
    copied = "started a copy" in output.stdout + output.stderr
    if resuming and (copied or session.session_id != launch.uuid):
        # Issue #13 §4 step 4: never a second writer. The copy is stopped by its own id, both
        # transcripts are kept, and the next resume (the supervisor's backoff) tries again.
        if not session.live:
            ctx.claude_for(launch.account).stop(session.id)
            msg = (
                f"claude is starting a COPY of {who} ({session.id}) instead of resuming "
                f"{launch.uuid}; cc asked claude to stop it, but with no process yet cannot verify "
                f"that: look for {session.id} in `ccs ls` before resuming {launch.uuid} again"
            )
            raise NotConfirmedError(msg)
        _stop_job(ctx, launch.account, session, pacing)
        msg = (
            f"claude started a COPY of {who} as conversation {session.session_id} "
            f"({session.id}) instead of resuming {launch.uuid}; cc stopped the copy and kept "
            f"both transcripts. `ccs resume {launch.uuid}` tries again"
        )
        raise CcError(msg)
    debug_log = _settled(ctx, launch, session, (pending, since), notes)
    return Started(launch, session, debug_log, since, tuple(notes))


def _note_launch(launch: Launch, seen: Observed | None, *, resuming: bool) -> None:
    """Tell a cancellable start (`start_guard`) what this launch is, before anything is made."""
    made = None
    if launch.worktree and not resuming and not launch.fork:
        made = _worktree_made(launch.work_dir, launch.worktree)
    start_guard.note_launch(
        start_guard.Launched(
            backend=launch.backend,
            account=launch.account.name if launch.account else "",
            name=launch.name,
            work_dir=launch.work_dir,
            uuid=launch.uuid if resuming else "",
            worktree=made,
            jobs_before=frozenset({seen.job.id}) if seen is not None and seen.job else frozenset(),
            resuming=resuming,
        )
    )
    if launch.pending is not None:
        start_guard.note_file(launch.pending)


def _worktree_made(work_dir: Path, name: str) -> start_guard.Made | None:
    """The worktree and branch `--worktree NAME` will make, when neither exists yet; else None."""
    if start_guard.current() is None:
        return None
    root = worktrees.checkout_root(work_dir)
    if root is None:
        return None
    path = root.joinpath(*worktrees.WORKTREES, name)
    branch = f"{worktrees.BRANCH_PREFIX}{name}"
    exists = worktrees.git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if path.exists() or path.is_symlink() or exists is not None:
        return None  # it was there before: never this start's to remove
    return start_guard.Made(root, path, branch)


def _note_record(ctx: Context, uuid: str) -> None:
    """Tell a cancellable start the record of `uuid` is about to be written, and what it was."""
    if start_guard.current() is None:
        return
    try:
        prior, known = sessions.get(ctx.paths, uuid), True
    except (CcError, OSError):
        prior, known = None, False
    start_guard.note_record(prior, known=known)


def _settled(
    ctx: Context,
    launch: Launch,
    session: Session,
    began: tuple[Path | None, float],
    notes: list[str],
) -> Path:
    """Name the debug file and record the session `--bg` started; its debug file's path.

    The session has started: from here a failure is a note on the result, never an error (a
    caller told "failed" starts the same work a second time).
    """
    pending, since = began
    if pending is not None:
        debug_log = ctx.paths.debug_log(session.session_id or session.id)
        try:
            _settle_debug_log(pending, debug_log)
        except OSError as error:
            # The file claude writes: the pending one, unless the rename happened before it failed
            # (an older final log may exist too, when a resume builds a new pending file).
            if pending.exists() and not pending.is_symlink():
                debug_log = pending  # the rename did not happen: claude writes the pending file
            notes.append(
                f"{session.id} started, but its debug file could not be settled ({error}); it is "
                f"at {debug_log}"
            )
    else:
        debug_log = debug_log_of(ctx.paths, session)
    if session.session_id:
        # A resume's caller holds the uuid's lock. A new conversation's uuid was unknown to
        # anyone until claude printed it, so there is nothing to exclude yet: no lock to take.
        try:
            _record_launch(
                ctx,
                launch,
                session.session_id,
                session,
                keep_argv=pending is None,
                starting=None if session.live else (since, False),
            )
        except (CcError, OSError) as error:
            notes.append(_not_recorded(ctx, session, error))
    return debug_log


def _not_recorded(ctx: Context, session: Session, error: CcError | OSError) -> str:
    """The note for a started session whose record could not be written: what is true of it."""
    head = f"{session.id} started, but cc could not record it ({error}). "
    stop = f"`claude stop {session.id}` stops it"
    if _records_or_none(ctx.paths).get(session.session_id) is None:
        return (
            f"{head}It runs, but cc has no record of it, so `ccs stop` and `ccs move` refuse it "
            f"until it is recorded (a keepalive binding that names it still lets `ccs supervise` "
            f"act on it); do not start it again. {stop}"
        )
    return (
        f"{head}It runs, and the record and keepalive binding it already had stand, so cc still "
        f"manages it, but they may be out of date (name, folder, options); do not start it "
        f"again. {stop}"
    )


@dataclass(frozen=True)
class _Running:
    """A `claude --bg` that exited 0: what it was asked, what it printed, and when."""

    launch: Launch
    output: Output
    since: float
    before: Session | None  # the job being resumed, as it was listed before the launch
    keep_argv: bool


def _await_start(ctx: Context, running: _Running, notes: list[str], pacing: Pacing) -> Session:
    """The session a launch started, as `decide` rules on what was seen of it.

    A resume that is still not listed is looked at once more, after the wait.
    """
    launch = running.launch
    uuid = "" if launch.fork else launch.uuid  # the conversation being resumed
    expected = _Expected(
        launch.name, uuid, running.since, str(launch.work_dir), before=running.before
    )
    seen = _find_started(ctx, running.output, expected, pacing, launch.account)
    outcome = decide(printed_id=bool(seen.printed), looks=seen.looks, resume=bool(uuid))
    if uuid and outcome in {Outcome.FAILED, Outcome.UNKNOWN}:
        if _last_look(ctx, launch, expected, seen) is not None:
            notes.append("started slowly: its record appeared after the wait")
        outcome = decide(printed_id=bool(seen.printed), looks=seen.looks, resume=True)
    if outcome is Outcome.STARTED and seen.live is not None:
        return seen.live
    session = seen.listed
    if outcome is Outcome.STARTED_NOTED and session is not None:
        if uuid and not session.session_id:
            return replace(session, session_id=uuid)  # its record is not filled in yet
        return session
    error = _not_started(ctx, running, expected, seen, outcome)
    if uuid and (outcome is Outcome.UNKNOWN or sessions.get(ctx.paths, uuid) is None):
        # Adopt has ended the original by now: never leave the conversation unrecorded. A record
        # that cannot be saved never changes the outcome, only adds a line to it.
        try:
            _record_launch(
                ctx,
                launch,
                uuid,
                None,
                keep_argv=running.keep_argv,
                starting=(running.since, True) if outcome is Outcome.UNKNOWN else None,
            )
        except (CcError, OSError) as saving:
            error.args = (f"{error}\nAlso: cc could not record this attempt ({saving}).",)
    raise error


def _last_look(ctx: Context, launch: Launch, expected: _Expected, seen: _Seen) -> Session | None:
    """Issue #13 §4 step 6: after the wait, look once more. Adds the look; a live job on bg."""
    now = observe(ctx, launch.uuid, launch.account)
    job = now.job
    if now.where is Where.UNKNOWN:
        seen.unread = SourceUnreadableError(now.why)
        seen.add(Look.UNREADABLE)
    elif now.where is Where.BG and now.live is not None:
        seen.add(Look.LIVE, now.live)
        return now.live
    elif job is None:
        seen.add(Look.ABSENT)
    elif job == expected.before:
        seen.add(Look.UNCHANGED, job)
    else:
        seen.add(Look.NO_PROCESS if job.state is State.DEAD and seen.printed else Look.ENDED, job)
    return None


def _not_started(
    ctx: Context, running: _Running, expected: _Expected, seen: _Seen, outcome: Outcome
) -> CcError:
    """The error for a start that `decide` ruled failed, or could not rule on."""
    who = seen.printed or repr(expected.name)
    printed = running.output.stdout.strip() or "(nothing)"
    if outcome is Outcome.UNKNOWN:
        known = (
            f"cannot read claude's session list ({seen.unread})"
            if Look.UNREADABLE in seen.looks
            else "claude still lists the old job as it was"
            if Look.UNCHANGED in seen.looks
            else f"no session {who} is listed"
        )
        recorded = "" if expected.session_id else " cc has not recorded it."
        return StartUnknownError(
            f"START UNKNOWN: `claude --bg` printed {who}, but ccs cannot tell whether it started: "
            f"{known}.{recorded}\nCheck: look for {who} in `ccs ls`.\n"
            f"It may still be starting: do not start it again yet."
        )
    if seen.ended is not None:
        return _ended_at_once(ctx.claude_for(running.launch.account), seen.ended, expected.name)
    return CcError(f"`claude --bg` exited 0 but no session {who} appeared; it printed: {printed}")


def _record_launch(
    ctx: Context,
    launch: Launch,
    uuid: str,
    session: Session | None,
    *,
    keep_argv: bool,
    starting: tuple[float, bool] | None,
) -> None:
    """Record what `launch` started; `session` is None when claude does not list it yet.

    `starting` is when it was launched and whether claude printed an id that cc never saw listed
    (a retry inside the grace is then "cannot tell"), if it has no process yet.
    """
    _note_record(ctx, uuid)
    noted, unconfirmed = "", False
    if starting is not None:
        began, unconfirmed = starting
        noted = datetime.fromtimestamp(began, tz=UTC).isoformat(timespec="seconds")
    record = sessions.Record(
        backend=launch.backend,
        dir=(session.cwd if session else "") or str(launch.work_dir),
        name=(session.name if session else "") or launch.name,
        argv=launch.options,
        account=launch.account.name if launch.account else "",
        chosen_by=launch.chosen_by,
        crew=launch.crew,
        starting_since=noted,
        unconfirmed=noted if unconfirmed else "",
        unattached=start_guard.mark(),
    )
    sessions.commit(ctx.paths, uuid, record, keep_argv=keep_argv)


def _launch_tmux(
    ctx: Context, launch: Launch, notes: list[str], pacing: Pacing, seen: Observed | None
) -> Started:
    """`start` on tmux (issue #13 §3): one pane on the agents server whose process is claude.

    cc mints a new conversation's uuid (`--session-id`), so the record, the debug file and the
    tmux name exist before claude does. `ccs _exec` rebuilds claude's environment inside the pane
    (the account's, never the server's). The start counts once claude lists that pane's pid under
    the conversation's uuid on the record's account.
    """
    if launch.fork:
        msg = "a fork starts in the background (bg); `--fork` never runs on tmux"
        raise CcError(msg)
    resuming = bool(launch.uuid)
    uuid = launch.uuid or mint_uuid()
    start_guard.note_conversation(uuid, minted=not resuming)
    if not resuming and _has_transcript(ctx, uuid, launch.account):
        msg = f"conversation {uuid} already has a transcript; cc will not reuse its id"
        raise CcError(msg)
    server = agents_server(ctx)
    server.panes()  # the server answers (or does not exist yet) before anything starts
    account = launch.account
    _pin_trust(ctx, launch.work_dir, account)
    debug_log = _tmux_debug_file(ctx, uuid, seen.job if seen else None, account)
    if not resuming:
        start_guard.note_file(debug_log)
    options = launch.options
    if resuming and not options and seen is not None and seen.job is not None:
        job = _jobs_of(ctx, account).jobs.get(seen.job.id)
        options = launch_options(job.respawn_flags) if job is not None else ()
    claude_argv = [
        str(ctx.claude.exe),
        "--resume" if resuming else "--session-id",
        uuid,
        "--name",
        launch.name,
        f"--remote-control={launch.name}",
        "--debug-file",
        str(debug_log),
        *options,
        *(("--worktree", launch.worktree) if launch.worktree and not resuming else ()),
        *(("--", launch.prompt) if launch.prompt and not resuming else ()),
    ]
    env_file = _launch_env_file(ctx, uuid, account)
    wrapper = [
        sys.executable,
        "-P",
        "-m",
        "agent_sessions",
        "_exec",
        "--env-file",
        str(env_file),
        "--cwd",
        str(launch.work_dir),
        "--",
        *claude_argv,
    ]
    name = tmux.session_name(uuid)
    since = time.time()
    # Recorded before the wait: a claude that registers late is still a session cc manages, not
    # an orphan pane nobody can name (codex, issue #13 §4 step 6).
    seen_record = sessions.Record(
        backend=sessions.TMUX,
        dir=str(launch.work_dir),
        name=launch.name,
        argv=options,
        account=account.name if account else "",
        chosen_by=launch.chosen_by,
        crew=launch.crew,
        unattached=start_guard.mark(),
    )
    _note_record(ctx, uuid)
    sessions.commit(ctx.paths, uuid, seen_record, keep_argv=resuming, preserve_stop=True)
    start_guard.note_pane(frozenset(p.id for p in server.session_panes(name)))
    try:
        pane = server.start(
            name, launch.work_dir, wrapper, uuid=uuid, account=account.name if account else ""
        )
    except CcError:
        if not resuming:  # no pane, no claude: nothing to manage
            sessions.update(ctx.paths, uuid, lambda _: None)
        raise
    session = _registered_recorded(ctx, (server, pane), launch, (uuid, since), pacing)
    if session.session_id != uuid:
        stop_process(
            session.pid or 0, process_tree.started_at(session.pid or 0) or "", sleep=pacing.sleep
        )
        msg = (
            f"claude in pane {pane} said it is conversation {session.session_id}, not {uuid}; "
            f"cc stopped it and kept both transcripts"
        )
        raise CcError(msg)
    record = sessions.Record(
        backend=sessions.TMUX,
        dir=session.cwd or str(launch.work_dir),
        name=session.name or launch.name,
        argv=options,
        account=account.name if account else "",
        chosen_by=launch.chosen_by,
        crew=launch.crew,
        unattached=start_guard.mark(),
    )
    # The background job it was moved from stays stopped: see `effective_state`.
    _refresh_record(ctx, uuid, record, pane, notes)
    return Started(launch, session, debug_log, since, tuple(notes), pane=pane)


def _registered_recorded(
    ctx: Context,
    where: tuple[tmux.Server, str],
    launch: Launch,
    began: tuple[str, float],
    pacing: Pacing,
) -> Session:
    """`_registered`, with what a start that did not register leaves behind in cc's record."""
    (server, pane), (uuid, since) = where, began
    try:
        return _registered(ctx, server, pane, uuid, launch.account, pacing)
    except _DiedError:
        if not launch.uuid:  # it never ran: no conversation to manage
            sessions.update(ctx.paths, uuid, lambda _: None)
        raise
    except CcError as error:
        if isinstance(error, StartUnknownError):
            _note_unconfirmed(ctx, uuid, since, error)
        msg = (
            f"{error}. It is recorded as {uuid} ({launch.name}): `ccs ls` shows it once claude "
            f"registers, and `ccs stop {uuid}` stops it"
        )
        raise type(error)(msg) from error


def _note_unconfirmed(ctx: Context, uuid: str, since: float, error: StartUnknownError) -> None:
    """Record a tmux start that could not be confirmed, as a background one is: a retry waits.

    A record that cannot be saved adds a line to the message and changes nothing else.
    """
    noted = datetime.fromtimestamp(since, tz=UTC).isoformat(timespec="seconds")
    try:
        sessions.update(
            ctx.paths,
            uuid,
            lambda r: None if r is None else replace(r, starting_since=noted, unconfirmed=noted),
        )
    except (CcError, OSError) as saving:
        error.args = (f"{error}\nAlso: cc could not record this attempt ({saving}).",)


def _refresh_record(
    ctx: Context, uuid: str, record: sessions.Record, pane: str, notes: list[str]
) -> None:
    """Write the record of what registered; it runs, and was recorded before it started."""
    try:
        sessions.commit(ctx.paths, uuid, record, preserve_stop=True)
    except (CcError, OSError) as error:
        notes.append(
            f"{uuid} started in pane {pane}, but cc could not refresh its record ({error}); "
            f"the record written before the start stands. Do not start it again"
        )


class _DiedError(CcError):
    """claude's pane died (or closed) before claude registered: the start failed for sure."""


def _launch_env_file(ctx: Context, uuid: str, account: Account | None) -> Path:
    """This launch's environment, for `ccs _exec` in the pane: a private file it reads once.

    A pane inherits the long-lived tmux server's environment, not this command's; the file
    carries this command's (`clean_env()`, or the account's) without putting it on any argv.
    """
    env = ctx.claude_for(account).child_env()
    folder = ctx.paths.state_dir / "launch"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{uuid}.env.json"
    start_guard.note_file(path)
    path.unlink(missing_ok=True)
    with path.open("x", encoding="utf-8") as out:
        path.chmod(0o600)
        json.dump(env, out)
    return path


def enter_launch_dir(directory: Path, env: dict[str, str]) -> None:
    """`ccs _exec --cwd`: move into the launch's folder before claude starts, and say so in PWD.

    tmux's `-c` is not enough: once the server's own folder is deleted (a repo re-cloned under
    it), tmux 3.8 starts every new pane in that dead folder, and claude refuses to start there.
    """
    try:
        os.chdir(directory)
    except OSError as error:
        msg = f"cannot start claude in {directory}: {error.strerror or error}"
        raise CcError(msg) from error
    env["PWD"] = str(directory)


# What tmux gives each pane itself: kept from the pane, never taken from the launching terminal.
PANE_VARIABLES = ("TERM", "TMUX", "TMUX_PANE", "COLORTERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION")


def read_launch_env(path: Path, pane: dict[str, str] | None = None) -> dict[str, str]:
    """`ccs _exec --env-file`: the launch's environment, with the pane's own terminal variables.

    The file is removed once read.
    """
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        msg = f"cannot read the launch environment {path}: {error}"
        raise CcError(msg) from error
    finally:
        path.unlink(missing_ok=True)
    if not isinstance(data, dict):
        msg = f"the launch environment {path} is not an object"
        raise CcError(msg)
    env = {str(k): str(v) for k, v in data.items() if k not in PANE_VARIABLES}
    env.update({k: v for k, v in (pane or {}).items() if k in PANE_VARIABLES})
    return env


def _pin_trust(ctx: Context, work_dir: Path, account: Account | None) -> None:
    """Write the folder's trust explicitly before an interactive claude starts in it.

    On first start an interactive claude records its own entry for the folder (false, trusting
    the parent), which would read as untrusted on the next resume (found validating 0.11.0). The
    caller already established that the folder is trusted.
    """
    folder = trust_key(work_dir)
    if is_trusted(folder, ctx.paths_for(account), in_repo=is_repo(work_dir)):
        grant(folder, ctx.paths_for(account))


def mint_uuid() -> str:
    """A new conversation's uuid, minted by cc for a tmux launch (tests replace it)."""
    return str(uuids.uuid4())


def _has_transcript(ctx: Context, uuid: str, account: Account | None = None) -> bool:
    """Does the projects folder of `account` already hold `<uuid>.jsonl`?

    A conversation's transcript is in the folder of the account it runs on, so only that account's
    folder counts (with no account: every one's). One that cannot be read, where none that can be
    holds it, raises `SourceUnreadableError`: "no" would be a guess. Another account's unreadable
    folder never matters to this one.
    """
    default = registry.Lister("", ctx.claude, ctx.paths.projects_dir, Path())
    listers = (ctx.lister(account),) if account else ctx.listers() or (default,)
    unreadable: SourceUnreadableError | None = None
    for lister in listers:
        try:
            if transcripts.find(lister.projects_dir, uuid) is not None:
                return True
        except SourceUnreadableError as error:
            unreadable = unreadable or error
    if unreadable is not None:
        raise unreadable
    return False


def _tmux_debug_file(ctx: Context, uuid: str, job: Session | None, account: Account | None) -> Path:
    """One file per conversation across backends: the job's own when it has one (triage 6)."""
    if job is not None:
        saved = _jobs_of(ctx, account).jobs.get(job.id)
        flags = list(saved.respawn_flags) if saved is not None else []
        if "--debug-file" in flags and flags.index("--debug-file") + 1 < len(flags):
            return Path(flags[flags.index("--debug-file") + 1]).resolve()
    return ctx.paths.debug_log(uuid)


def _registered(
    ctx: Context,
    server: tmux.Server,
    pane: str,
    uuid: str,
    account: Account | None,
    pacing: Pacing,
) -> Session:
    """The claude record whose pid is `pane`'s, on `account`, within `find_wait` (§3 Validation).

    A pane that died says so with its last screen (`remain-on-exit failed`). After the wait the
    conversation is observed once more: live on tmux is the session, anything else fails.
    """
    deadline = time.monotonic() + pacing.find_wait
    looks: list[Look] = []
    why = ""
    gate = _Gate(process_file.Wake(_account_dir(ctx, account)))
    while True:
        # The pane is checked on every pass (it is what says a start failed); claude's list is
        # asked for by the gate's schedule, and on the pass that may end the wait.
        ask = gate.due() or time.monotonic() + pacing.poll >= deadline
        look, mine, said = _tmux_look(ctx, server, pane, account, ask=ask)
        if mine is not None:
            return mine
        if look is not None:
            looks.append(look)
            if look is Look.UNREADABLE:
                gate.soon()
        why = said or why
        if time.monotonic() >= deadline:
            break
        pacing.sleep(pacing.poll)
    seen = observe(ctx, uuid, account)
    if seen.where is Where.TMUX and seen.live is not None:
        return seen.live
    if seen.where is Where.STOPPED and (seen.pane is None or seen.pane.dead):
        raise _pane_gone(server, pane, seen.pane)  # it died after the last look: a failure
    if seen.where is Where.UNKNOWN:
        looks.append(Look.UNREADABLE)
        why = seen.why
    else:
        looks.append(Look.ABSENT)
    # The pane is up: a claude that is not listed, or a list that cannot be read, is not a failure.
    if decide(printed_id=True, looks=looks, resume=bool(uuid)) is Outcome.UNKNOWN:
        known = f"cannot read claude's session list ({why})" if why else "claude has not listed it"
        msg = (
            f"START UNKNOWN: claude in tmux pane {pane} has not registered within "
            f"{pacing.find_wait:g} s: {known}.\nCheck: `ccs ls`.\n"
            f"It may still be starting: do not start it again yet."
        )
        raise StartUnknownError(msg)
    msg = f"claude in tmux pane {pane} did not register within {pacing.find_wait:g} s"
    raise CcError(msg)


def _tmux_look(
    ctx: Context, server: tmux.Server, pane: str, account: Account | None, *, ask: bool = True
) -> tuple[Look | None, Session | None, str]:
    """One look at a started pane: its claude's record, or why the look could not be read.

    With `ask` false only the pane is checked, and the look is `None`: nothing new was seen.

    Raises:
        _DiedError: the pane is gone or dead (a failure for sure). tmux or `claude agents` not
            answering is a look that was not read, never a failure.
    """
    try:
        found = next((p for p in server.panes() or () if p.id == pane), None)
    except CcError as error:
        return Look.UNREADABLE, None, str(error)
    if found is None or found.dead:
        raise _pane_gone(server, pane, found)
    if not ask:
        return None, None, ""
    try:
        listed = read_account_sessions(ctx, account, include_all=False)
    except CcError as error:
        return Look.UNREADABLE, None, str(error)
    mine = next((s for s in listed if s.pid == found.pid and not s.background), None)
    return (Look.LIVE, mine, "") if mine is not None else (Look.ABSENT, None, "")


def _pane_gone(server: tmux.Server, pane: str, found: tmux.Pane | None) -> _DiedError:
    """The failure for a pane that is gone or dead (`found`), with its screen if there is one.

    Both `_tmux_look` and the last observation judge a pane with this.
    """
    status = f"exited {found.dead_status}" if found is not None else "exited"
    tail = _pane_screen(server, pane) if found is not None else ""
    return _DiedError(f"claude in tmux pane {pane} {status} right after starting\n{tail}")


def _pane_screen(server: tmux.Server, pane: str) -> str:
    """The last of a dead pane's screen; empty if tmux cannot say (the pane is dead either way)."""
    try:
        return server.capture(pane)[-1500:]
    except CcError:
        return ""


def _finish(ctx: Context, started: Started, pacing: Pacing) -> NewResult:
    """The RC evidence for what `_launch` started, and what `new`/`resume`/`adopt` report."""
    launch, session = started.launch, started.session
    claude = ctx.claude_for(launch.account)
    seen = _LastLook()
    outcome, link, rc_notes = _wait_for_rc(ctx, started, pacing, seen)
    if launch.account is not None and ctx.multi:
        note = started_bridge_note(ctx, launch.account, session.id)  # a note only: it has started
        rc_notes.extend([note] if note else [])
    if launch.backend == sessions.TMUX:
        result = NewResult(
            session=session,
            work_dir=launch.work_dir,
            debug_log=started.debug_log,
            outcome=outcome,
            link=link,
            notes=(*started.notes, *rc_notes),
            attach=None,
            account=launch.account.name if launch.account else "",
        )
        return result if launch.detach else _with_pane_attach(ctx, result)
    unlisted = ""
    # Only a session cc holds a record of is one cc manages: a failed save says the opposite.
    recorded = bool(session.session_id) and bool(
        _records_or_none(ctx.paths).get(session.session_id)
    )
    again = "cc manages it; do not start it again" if recorded else "Do not start it again"
    if not session.live:  # it was still starting: look once more, unless the wait just did
        try:
            if seen.fresh and seen.session is not None:  # that last pass's listing is the look
                session = seen.session
            else:
                session = _listed_again(ctx, session, launch.account)
        except (CcError, OSError) as error:
            unlisted = str(error)
        else:
            if not session.live and session.state is not State.DEAD:
                raise _ended_at_once(claude, session, launch.name)
    if unlisted:
        outcome = STARTING
        rc_notes.append(
            f"claude started {session.id} but cc could not read its session list again "
            f"({unlisted}), so cannot tell yet whether it runs. {again}, "
            f"`ccs ls` shows when it runs"
        )
    elif session.state is State.DEAD:
        outcome = STARTING
        rc_notes.append(
            f"claude lists {session.id} with no process yet: it may still be starting. "
            f"{again}, `ccs ls` shows when it runs"
        )
    return NewResult(
        session=session,
        work_dir=launch.work_dir,
        debug_log=started.debug_log,
        outcome=outcome,
        link=link,
        notes=(*started.notes, *rc_notes),
        attach=None if launch.detach or outcome == STARTING else claude.attach_argv(session.id),
        account=launch.account.name if launch.account else "",
        attach_env=None if launch.detach else ctx.exec_env(launch.account),
    )


def _pending_debug_file(ctx: Context) -> Path:
    pending = ctx.paths.log_dir / f"pending-{secrets.token_hex(6)}.debug.log"
    pending.parent.mkdir(parents=True, exist_ok=True)
    return pending


def _session_argv(ctx: Context, request: NewRequest, name: str, pending: Path) -> tuple[str, ...]:
    """The flags `new`, a flagged `resume` and `adopt` share: config defaults, request overrides."""
    return _new_argv(ctx, request, name, pending).build()


def _new_argv(ctx: Context, request: NewRequest, name: str, pending: Path) -> NewArgv:
    cfg = ctx.config.new
    if request.options is not None:  # a session's own options, as they are
        return NewArgv(
            name=name,
            permission="",
            debug_file=pending,
            worktree=request.worktree or "",
            prompt=request.prompt,
            saved=request.options,
        )
    return NewArgv(
        name=name,
        permission=cfg.permission if request.permission is None else request.permission,
        debug_file=pending,
        model=cfg.model if request.model is None else request.model,
        agent=cfg.agent if request.agent is None else request.agent,
        effort=cfg.effort if request.effort is None else request.effort,
        worktree=request.worktree or "",
        prompt=request.prompt,
        extra=request.extra,
    )


def exec_environment(account: str | None, home: Path | None = None) -> dict[str, str]:
    """`ccs _exec`'s environment for claude in an agents tmux pane (issue #13 §3, §6A).

    With no `[accounts]`: `clean_env()`, the filter every launch uses. With `--account NAME`:
    that account's environment (`accounts.account_env`), which drops whatever account variables
    the long-lived tmux server inherited and sets `CLAUDE_CONFIG_DIR` only for a non-home account.
    Neither carries a colour choice (`without_colour_choice`).
    """
    home = Path.home() if home is None else home
    config = load_config(home)
    if config.accounts is None:
        if account:
            msg = "--account needs [accounts] in ~/.config/cc/config.toml"
            raise CcError(msg)
        return without_colour_choice(clean_env())
    found = accounts.get(config, account) if account else config.accounts.home
    return without_colour_choice(accounts.account_env(config, found, home))


def passthrough_command(
    ctx: Context, args: list[str], cwd: Path, *, account: str | None = None
) -> tuple[list[str], dict[str, str], list[str]]:
    """`cc claude [--account N | --pool P] [--force-settings] ARGS…` in multi-account mode.

    The third result is what to say on stderr. A pool is not chosen by usage here: ARGS may
    continue or resume a conversation that belongs to one account, so the account is the pool's
    first that passes the identity check, as before usage existed; if it is cooling, a line says so.

    The account follows the same rules as `new` for `cwd`, and the identity check runs before the
    exec. The exec inherits this environment with only the account variables adjusted. `account`
    is what `ccs --account NAME claude` named: a leading `--account` or `--pool` wins over it.
    """
    default, account, pool = account, None, None
    force = False
    rest = list(args)
    while rest:
        word = rest[0]
        flag, _, value = word.partition("=")
        if flag in {"--account", "--pool"}:
            if not value:
                if len(rest) < 2:  # ruff: ignore[magic-value-comparison] the flag and its value
                    msg = f"{flag} needs a name"
                    raise CcError(msg)
                value, rest = rest[1], rest[2:]
            else:
                rest = rest[1:]
            if flag == "--account":
                account = value
            else:
                pool = value
        elif word == "--force-settings":
            force, rest = True, rest[1:]
        else:
            break
    if account is None and pool is None:
        account = default
    request = NewRequest(account=account, pool=pool, extra=tuple(rest), force_settings=force)
    chosen = choose_account(ctx, request, cwd, by_usage=False)
    notes = list(chosen.notes)
    if chosen.account is not None:
        status = usage.status(
            ctx.paths.state_dir,
            chosen.account.name,
            limit=accounts.table(ctx.config).limit_percent,
        )
        if status.kind is usage.Kind.COOLING:
            notes.append(
                f"{chosen.account.name} is {status}; `--account NAME` runs another account"
            )
    env = ctx.exec_env(chosen.account) or {}
    return ctx.claude_for(chosen.account).passthrough_argv(tuple(rest)), env, notes


# --- resume ---------------------------------------------------------------------------------------


def resolve_resumable(ref: str, reg: registry.Registry, only: str = "") -> Session:
    """A session to resume: live or stopped background, or a transcript, by id, uuid or name.

    With `only`, just that account's sessions can match, and one that is only on another account
    is refused by that account's name.

    Raises:
        CcError: nothing matches, or several stopped sessions share the name (they are listed, with
            their ids and directories, so the caller can pick one; spec §6).
    """
    # A conversation with a job is resumable whichever of its records stands for it (a live one
    # outside cc refuses later, under the lock); an ended job's id names it through its alias.
    candidates = [
        s
        for s in reg.sessions
        if s.background
        or s.kind in {TRANSCRIPT_KIND, RECORD_KIND}
        or s.ref in reg.bg_ids
        or s.session_id in reg.managed  # a live tmux session: resume attaches to it
    ]
    owners_elsewhere: set[str] = set()
    if only:
        owners_elsewhere = {
            s.account for s in candidates if _names(s, reg.aliases.get((s.account, ref), ref))
        } - {only}
        candidates = [s for s in candidates if s.account == only]
        ref = reg.aliases.get((only, ref), ref)
    else:
        ref = {old: kept for (_, old), kept in reg.aliases.items()}.get(ref, ref)
    exact = [s for s in candidates if ref in {s.id, s.session_id} and ref]
    owners = sorted({s.account for s in exact})
    if len(owners) > 1:
        msg = (
            f"{ref} is in more than one account ({', '.join(owners)}): someone copied its "
            f"transcript by hand, and cc will not guess which one owns it"
        )
        raise CcError(msg)
    if exact:
        return exact[0]
    by_name = [s for s in candidates if s.name == ref]
    # After a `/clear` the conversation before it has the same name: the session is the later one.
    by_name = [s for s in by_name if s.session_id not in reg.continued] or by_name
    live = [s for s in by_name if s.live]
    if len(live) == 1:
        return live[0]
    if len(by_name) == 1:
        return by_name[0]
    if by_name:
        lines = "\n".join(
            f"  {s.ref}  {s.state.value:8}  {s.cwd}" for s in sorted(by_name, key=sort_key)
        )
        msg = f"{ref!r} names {len(by_name)} sessions; resume one by id:\n{lines}"
        raise CcError(msg)
    if owners_elsewhere:
        raise elsewhere_error(ref, owners_elsewhere, only)
    msg = (
        f"no session {ref}"
        if SHORT_ID.match(ref) or UUID.match(ref)
        else f"no session named {ref!r}"
    )
    raise CcError(msg)


def stopped_instead(ctx: Context, ref: str) -> Session | None:
    """The stopped session `ref` names, for `attach` to offer to resume once nothing live resolved.

    `None` when a live session has that name: why it cannot be attached to is the error to show.

    Raises:
        CcError: nothing matches, several stopped sessions share the name (listed with ids), or it
            is still starting.
    """
    reg = ctx.read(include_all=True, with_transcripts=True, with_subagents=False)
    here = [s for s in reg.sessions if not ctx.only or s.account == ctx.only]
    if any(s.live and _names(s, ref) for s in here):
        return None
    found = resolve_resumable(ref, reg, ctx.only)
    record = sessions.get(ctx.paths, found.session_id)
    found = effective_state(found, record)
    # A tmux session cc has just launched is only a record until claude lists it: not stopped.
    if found.state is State.STARTING or _launch_noted(record):
        msg = f"{found.name or found.ref} is still starting; attach again in a moment"
        raise CcError(msg)
    return found if found.state in RESUMABLE_STATES else None


def resume_session(  # ruff: ignore[too-many-arguments] one keyword per CLI/MCP input
    ctx: Context,
    ref: str,
    *,
    detach: bool,
    fork: NewRequest | None = None,
    trust: bool = False,
    pacing: Pacing = Pacing(),
    account: str | None = None,
    backend: str | None = None,
    audit_by: str = "cli",
) -> NewResult:
    """Bring a session back: a bare `claude --bg --resume <uuid>` reuses its saved options.

    A `fork` request starts a copy on purpose, with new options; a transcript (a session cc never
    started, so nothing is saved for it) always gets the full set of flags. A session that is
    already running is attached to, not started twice. The directory must be trusted, or approved
    in trusted-dirs (`trust` approves it now), before claude is run: `claude --bg` refuses an
    untrusted one.

    A session runs on the account it started on, for its whole life (issue #14 §4): `account`,
    when given, must be that account, and is otherwise refused.

    The conversation's lock is held from the check that it is not running until it is recorded
    (issue #13 §4); a name cc picks (a fork's, a transcript's) is picked under the creation lock.
    `backend` starts a stopped session cc manages on that backend from now on (`ccs move` moves a
    running one).
    """
    with audit_lifecycle_failure(ctx, "resume", ref, audit_by):
        options = _ResumeOptions(detach, fork, trust, pacing, account, backend)
        started = _resume_start(ctx, ref, options)
        return _resume_finish(ctx, started, pacing, audit_by)


@dataclass(frozen=True)
class _ResumeOptions:
    detach: bool
    fork: NewRequest | None = None
    trust: bool = False
    pacing: Pacing = field(default_factory=Pacing)
    account: str | None = None
    backend: str | None = None


@dataclass(frozen=True)
class _ResumeStarted:
    """A resume launched under its locks, waiting for `_resume_finish` to settle it."""

    done: NewResult | Started
    audit_id: str | None  # the session to record a `resume` event for; None for a fork


def _resume_start(ctx: Context, ref: str, options: _ResumeOptions) -> _ResumeStarted:
    """Resolve and launch under the creation/session locks, released before the finish step."""
    detach, fork, trust = options.detach, options.fork, options.trust
    pacing, backend = options.pacing, options.backend
    reg = ctx.read(include_all=True, with_transcripts=True, with_subagents=False)
    target = resolve_resumable(ref, reg, ctx.only)
    owner = session_account(ctx, target, options.account)
    if fork is not None:
        if backend == sessions.TMUX:
            msg = "a fork starts in the background (bg); `--fork` and `--tmux` cannot be combined"
            raise CcError(msg)
        with keepalive.creation_lock(ctx.paths):
            request = replace(fork, detach=detach, trust=trust)
            return _ResumeStarted(_fork(ctx, target, owner, request, pacing), None)
    events.validate(ctx.paths)
    with contextlib.ExitStack() as held:
        if not target.background:  # a transcript: cc picks its name
            held.enter_context(keepalive.creation_lock(ctx.paths))
        held.enter_context(keepalive.session_lock(ctx.paths, target.session_id))
        if backend is not None:
            _repoint(ctx, target, backend)
        done = _resume_held(ctx, target, owner, detach=detach, trust=trust, pacing=pacing)
    return _ResumeStarted(done, target.session_id)


def _resume_finish(
    ctx: Context, started: _ResumeStarted, pacing: Pacing, audit_by: str
) -> NewResult:
    """Wait for the launch to settle (no lock held) and record the resume."""
    done = started.done
    result = done if isinstance(done, NewResult) else _finish(ctx, done, pacing)
    if started.audit_id is not None and result.outcome != "already running":
        try:
            lifecycle_event(ctx, "resume", started.audit_id, audit_by, started.audit_id)
        except (CcError, OSError) as error:  # it has started: the audit is what is missing
            who = result.session.name or result.session.ref
            note = (
                f"{who} resumed, but its audit event could not be written ({error}); "
                f"do not resume it again"
            )
            result = replace(result, notes=(*result.notes, note))
    return result


def _repoint(ctx: Context, target: Session, backend: str) -> None:
    """`resume --tmux|--bg`: where a stopped managed session starts from now on (account kept)."""
    who = target.name or target.ref
    if backend not in sessions.BACKENDS:
        msg = f"backend must be one of {', '.join(sessions.BACKENDS)}, not {backend!r}"
        raise CcError(msg)
    record = _record_of(ctx, target.session_id, who)
    if record is None:
        msg = f"{who} is not a session cc manages: it resumes on bg (`ccs move` it after)"
        raise CcError(msg)
    if record.backend == backend:
        return
    if any(b.session_id == target.session_id for b in keepalive.read_bindings(ctx.paths).values()):
        msg = f"{who} is a keepalive session: it always runs on bg"
        raise CcError(msg)
    seen = observe(ctx, target.session_id, ctx.account(target.account))
    seen.refuse_unsure(who)  # never re-point while it might still be running
    if seen.running:
        msg = f"{who} is running ({seen.where.value}); `ccs move {who} --to {backend}` moves it"
        raise CcError(msg)
    sessions.update(
        ctx.paths, target.session_id, lambda r: None if r is None else replace(r, backend=backend)
    )


def resume_held(
    ctx: Context,
    uuid: str,
    *,
    detach: bool = True,
    pacing: Pacing = Pacing(),
    account: str | None = None,
) -> NewResult:
    """`resume_session` for a caller that already holds `uuid`'s lifecycle lock (the supervisor).

    It never takes the creation lock (issue #13 §4: creation, then uuid, never the other way).
    """
    reg = ctx.read(include_all=True, with_transcripts=True, with_subagents=False)
    target = resolve_resumable(uuid, reg, ctx.only)
    owner = session_account(ctx, target, account)
    done = _resume_held(ctx, target, owner, detach=detach, trust=False, pacing=pacing)
    return done if isinstance(done, NewResult) else _finish(ctx, done, pacing)


def session_account(ctx: Context, session: Session, wanted: str | None = None) -> Account | None:
    """The account `session` lives on, refusing a different `wanted` one or a conflicting record."""
    if not ctx.multi:
        if wanted:
            msg = "--account needs [accounts] in ~/.config/cc/config.toml"
            raise CcError(msg)
        return None
    found = accounts.get(ctx.config, session.account)
    who = session.name or session.ref
    if wanted and wanted != found.name:
        msg = (
            f"{who} lives on {found.name}; its conversation is not visible to {wanted}. "
            f"`ccs new --account {wanted}` starts a new session there"
        )
        raise CcError(msg)
    recorded = recorded_accounts(ctx.paths, session, accounts.table(ctx.config).home.name)
    if recorded and found.name not in recorded:
        msg = (
            f"{who} was started on {', '.join(sorted(recorded))} but is seen on {found.name} "
            f"(a transcript {GATE_COPIED}?); cc refuses to act on it"
        )
        raise CcError(msg)
    return found


def _record_of(ctx: Context, uuid: str, who: str) -> sessions.Record | None:
    """The uuid's record; one migration marked `conflict` is refused (issue #13 §1)."""
    record = sessions.get(ctx.paths, uuid)
    if record is not None and record.conflict:
        msg = (
            f"{who} was recorded on {', '.join(record.conflict)} (a transcript {GATE_COPIED}?); "
            f"cc refuses to act on it"
        )
        raise CcError(msg)
    return record


def _work_dir(directory: str, who: str) -> Path:
    if not directory:
        msg = f"cannot resume {who}: its directory is not recorded"
        raise CcError(msg)
    work_dir = Path(directory)
    if not work_dir.is_dir():
        msg = f"cannot resume {who}: its directory {work_dir} is gone"
        raise CcError(msg)
    return work_dir


def _already_running(
    ctx: Context, target: Session, seen: Observed, owner: Account | None, *, detach: bool
) -> NewResult:
    who = target.name or target.ref
    live = seen.live
    if live is not None and seen.where is Where.TMUX:
        result = NewResult(
            session=live,
            work_dir=Path(live.cwd),
            debug_log=ctx.paths.debug_log(live.session_id),
            outcome="already running",
            link=None,
            notes=(f"{who} is running in tmux; attaching instead",),
            attach=None,
            account=owner.name if owner else "",
        )
        return result if detach else _with_pane_attach(ctx, result)
    if live is None or seen.where is not Where.BG:
        msg = f"{who} is running outside cc (pid {live.pid if live else '?'}); attach where it runs"
        raise CcError(msg)
    return NewResult(
        session=live,
        work_dir=Path(live.cwd),
        debug_log=debug_log_of(ctx.paths, live),
        outcome="already running",
        link=None,
        notes=(f"{who} is running; attaching instead",),
        attach=None if detach else ctx.claude_for(owner).attach_argv(live.id),
        account=owner.name if owner else "",
        attach_env=None if detach else ctx.exec_env(owner),
    )


def _earlier_attempt(who: str, record: sessions.Record | None) -> StartUnknownError:
    """A retry while an earlier start of `who` is unconfirmed: unknown again, never a second one."""
    began = datetime.fromisoformat(record.starting_since).timestamp() if record else 0.0
    left = max(0, round(began + START_GRACE - time.time()))
    return StartUnknownError(
        f"START UNKNOWN: an earlier start of {who} printed a job id that ccs could not confirm, "
        f"and no running session shows for it yet.\nCheck: look for {who} in `ccs ls`.\n"
        f"Not starting a second one for another {left} s; after that `ccs resume {who}` starts "
        f"it again if nothing runs."
    )


def _latest_name(
    ctx: Context, uuid: str, directory: str, account: Account | None, *, search: bool = True
) -> str:
    """The name the conversation itself has, "" when it has none or cannot be read.

    Newer than the record's when it was renamed in Claude and stopped before cc next looked.
    """
    projects = ctx.lister(account).projects_dir if account else ctx.paths.projects_dir
    try:
        path = transcripts.transcript_path(projects, uuid, directory, search=search)
        return transcripts.latest_title(path) if path else ""
    except SourceUnreadableError:
        return ""


def refresh_names(ctx: Context) -> None:
    """Save the names stopped tmux sessions were last given in Claude.

    Claude does not list those, so cc's record is the only name they are shown and found by. For
    the supervisor's start: a crash can come between a rename and the next look at the session.
    Only the folder's own project is looked in: every record is read, so it must stay cheap.
    """
    try:
        records = sessions.read(ctx.paths)
    except SourceUnreadableError:
        return
    for uuid, record in records.items():
        if record.backend != sessions.TMUX or record.conflict:
            continue
        try:
            account = ctx.account(record.owner(_home_name(ctx)))
        except CcError:  # an account that is no longer configured
            continue
        name = _latest_name(ctx, uuid, record.dir, account, search=False)
        if name and name != record.name:
            follow.save_name(ctx.paths, uuid, name)


def _resume_held(
    ctx: Context,
    target: Session,
    owner: Account | None,
    *,
    detach: bool,
    trust: bool,
    pacing: Pacing,
) -> NewResult | Started:
    """Resume `target` (not a fork); the caller holds its uuid's lock. Running: attach instead."""
    uuid = target.session_id
    who = target.name or target.ref
    record = _record_of(ctx, uuid, who)
    seen = observe(ctx, uuid, owner)
    seen.refuse_unsure(who)
    if seen.running:
        return _already_running(ctx, target, seen, owner, detach=detach)
    # cc's note counts whatever claude lists: it can still show the job as it was before.
    failed = seen.job is not None and seen.job.state is State.FAILED
    counts = _note_counts(record, seen)
    noted = counts and not failed
    # An unconfirmed attempt inside its grace wins over whatever a job that is not running shows
    # (absent, stopped, dead, failed, no process): only a running one changes that, above.
    earlier = counts and record is not None and bool(record.unconfirmed)
    listed = not earlier and (_is_starting(seen.job, record) or noted)  # no process yet
    look = Look.NO_PROCESS if listed else Look.ABSENT
    outcome = decide(printed_id=False, looks=[look], resume=True, earlier_attempt=earlier)
    if outcome is Outcome.UNKNOWN:
        raise _earlier_attempt(who, record)
    if outcome is Outcome.STARTED_NOTED:
        starting = seen.job or target
        return NewResult(
            session=starting,
            work_dir=Path(starting.cwd),
            debug_log=debug_log_of(ctx.paths, starting),
            outcome=STARTING,
            link=None,
            notes=(f"{who} is still starting; not started a second time",),
            attach=None,
            account=owner.name if owner else "",
        )
    work_dir = _work_dir(record.dir if record and record.dir else target.cwd, who)
    notes: list[str] = []
    trust_note = ensure_trusted(
        work_dir, ctx.paths_for(owner), approve_now=trust, auto=ctx.config.trust.auto
    )
    if trust_note:
        notes.append(trust_note)
    if record is not None and record.backend == sessions.TMUX:
        launch = Launch(
            work_dir=work_dir,
            name=_latest_name(ctx, uuid, record.dir, owner) or target.name or record.name,
            args=(),
            options=record.argv,
            pending=None,
            account=owner,
            uuid=uuid,
            chosen_by="session",
            detach=detach,
            backend=sessions.TMUX,
        )
        return _launch(ctx, launch, notes, pacing, seen)
    if seen.job is not None:  # bare: the job's saved options, and no copy
        launch = Launch(
            work_dir=work_dir,
            name=target.name,
            args=("--resume", uuid),
            options=record.argv if record else (),
            pending=None,
            account=owner,
            uuid=uuid,
            chosen_by="session",
            detach=detach,
        )
        return _launch(ctx, launch, notes, pacing, seen)
    name = unique_name(target.name or default_name(work_dir), _live_names(ctx))
    pending = _pending_debug_file(ctx)
    request = NewRequest(options=record.argv) if record and record.argv else NewRequest()
    entry = keepalive_entry(ctx, target)
    if entry is not None:  # its own permission and agent win, as in every start of a keepalive
        request = (
            replace(request, permission=entry.permission, agent=entry.agent or None)
            if request.options is None
            else replace(request, options=_entry_options(entry, request.options, keep_agent=True))
        )
    built = _new_argv(ctx, request, name, pending)
    notes.append(
        "resuming with its recorded options (no job saved them)"
        if record
        else "resuming a transcript with cc's options (nothing was saved)"
    )
    launch = Launch(
        work_dir=work_dir,
        name=name,
        args=("--resume", uuid, *built.build()),
        options=built.options(),
        pending=pending,
        account=owner,
        uuid=uuid,
        chosen_by="session",
        detach=detach,
    )
    return _launch(ctx, launch, notes, pacing, seen)


def _fork(
    ctx: Context, target: Session, owner: Account | None, request: NewRequest, pacing: Pacing
) -> Started:
    """A deliberate copy: `--resume <uuid> --fork-session` with new options (a new conversation)."""
    who = target.name or target.ref
    work_dir = _work_dir(target.cwd, who)
    notes: list[str] = []
    trust_note = ensure_trusted(
        work_dir, ctx.paths_for(owner), approve_now=request.trust, auto=ctx.config.trust.auto
    )
    if trust_note:
        notes.append(trust_note)
    base = request.name or (f"{target.name}-fork" if target.name else "")
    name = unique_name(base or default_name(work_dir), _live_names(ctx))
    pending = _pending_debug_file(ctx)
    built = _new_argv(ctx, request, name, pending)
    # `--fork-session` says "a new conversation id" explicitly: a transcript has no saved options
    # whose override would make claude start a copy on its own.
    notes.append("copy")
    launch = Launch(
        work_dir=work_dir,
        name=name,
        args=("--resume", target.session_id, "--fork-session", *built.build()),
        options=built.options(),
        pending=pending,
        account=owner,
        uuid=target.session_id,
        fork=True,
        chosen_by="session",
        detach=request.detach,
    )
    return _launch(ctx, launch, notes, pacing)


# --- adopt ----------------------------------------------------------------------------------------

STOP_GRACE = 10.0  # seconds for a SIGTERMed session to archive its web session
LEGACY_PREFIX = "tmux:"


@dataclass(frozen=True)
class AdoptTarget:
    """An interactive session running outside cc, and where it runs."""

    session: Session
    where: str
    start_time: str  # as `ps` prints it: the identity check before every signal

    @property
    def legacy(self) -> bool:
        return self.where.startswith(LEGACY_PREFIX)


def adopt_targets(reg: registry.Registry) -> list[AdoptTarget]:
    """Every interactive session with a pid, with its placement and current start time."""
    targets: list[AdoptTarget] = []
    for s in reg.sessions:
        if s.kind != "interactive" or s.pid is None:
            continue
        started = process_tree.start_time(s.pid)
        if started is None:
            continue
        targets.append(AdoptTarget(s, reg.placements.get(s.ref, registry.UNPLACED), started))
    return targets


def resolve_adoptable(ref: str, reg: registry.Registry, only: str = "") -> AdoptTarget:
    """The one interactive session `ref` (a name, a pid or a uuid) names; `only` on that account."""
    named = [
        t
        for t in adopt_targets(reg)
        if ref in {t.session.name, t.session.session_id}
        or (ref.isdigit() and t.session.pid == int(ref))
    ]
    matches = [t for t in named if not only or t.session.account == only]
    if len(matches) == 1:
        return matches[0]
    if matches:
        ids = ", ".join(f"pid {t.session.pid} ({t.where})" for t in matches)
        msg = f"{ref!r} names {len(matches)} interactive sessions ({ids}); use the pid"
        raise CcError(msg)
    background = [s for s in reg.sessions if s.background and ref in {s.name, s.id}]
    owners = {s.account for s in (*(t.session for t in named), *background)}
    if only and owners and only not in owners:
        raise elsewhere_error(ref, owners, only)
    if background:
        msg = f"{ref!r} is already a background session; nothing to adopt"
        raise CcError(msg)
    msg = f"no interactive session {ref!r} (names, pids and uuids are accepted)"
    raise CcError(msg)


def _still_same(pid: int, start_time: str) -> bool:
    """The pid still runs as the process read earlier; `ps` failing raises (fail closed)."""
    return process_tree.running(pid, start_time)


def stop_process(
    pid: int,
    start_time: str,
    *,
    grace: float = STOP_GRACE,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """SIGCONT + SIGTERM, `grace` seconds, then SIGKILL: exactly the pid whose start time matches.

    Returns how it ended, once the process is verifiably gone: after a SIGKILL too (issue #13
    §3), and unreadable evidence fails closed. Never touches a parent (a tmux session).
    """
    if not _still_same(pid, start_time):
        msg = f"pid {pid} is not the process read earlier (it exited or the pid was reused)"
        raise CcError(msg)
    os.kill(pid, signal.SIGCONT)
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not _still_same(pid, start_time):
            return "exited after SIGTERM"
        sleep(0.2)
    if _still_same(pid, start_time):
        os.kill(pid, signal.SIGKILL)
        if not process_tree.wait_gone(pid, start_time, wait=grace, sleep=sleep):
            msg = f"pid {pid} still runs after SIGKILL: cannot verify it stopped"
            raise NotConfirmedError(msg)
        return f"killed after {grace:g} s"
    return "exited after SIGTERM"


def adopt_session(  # ruff: ignore[too-many-arguments] one keyword per CLI flag
    ctx: Context,
    target: AdoptTarget,
    request: NewRequest,
    *,
    force: bool = False,
    trust: bool = False,
    grace: float = STOP_GRACE,
    pacing: Pacing = Pacing(),
) -> NewResult:
    """Move an external session into a background one: stop it, then `--bg --resume` its uuid.

    Refused mid-turn (status busy) unless `force`. Before anything is stopped the directory must
    still exist and be trusted, or approved in trusted-dirs (`trust` approves it now): `claude
    --bg` refuses an untrusted folder, and finding that out after the stop would leave the
    conversation stopped. `request.trust` is not consulted; it defaults on for `new`. For a legacy
    tmux pane only the claude process is signalled; the pane, its shell and the tmux session are
    left alone (spec §6).
    """
    s = target.session
    if s.state is State.BUSY and not force:
        msg = f"{s.name or s.pid} is mid-turn (busy); wait, or pass --force to interrupt it"
        raise CcError(msg)
    if not s.session_id:
        msg = f"pid {s.pid} has no session id in `claude agents --json`; cannot resume it"
        raise CcError(msg)
    work_dir = Path(s.cwd)
    if not work_dir.is_dir():
        msg = f"cannot adopt {s.name or s.pid}: its directory {work_dir} is gone"
        raise CcError(msg)
    owner = session_account(ctx, s)
    if sessions.managed(sessions.read(ctx.paths), s.session_id, s.account, _home_name(ctx)):
        msg = (
            f"{s.name or s.pid} is a session cc manages; adopt only takes sessions started "
            f"outside cc. Stop it where it runs, then `ccs resume` it"
        )
        raise CcError(msg)
    if owner is not None:
        # Before anything is stopped: a session that could not come back must keep running.
        accounts.check_launch(_gate(ctx, owner), owner, work_dir)
    trust_note = ensure_trusted(
        work_dir, ctx.paths_for(owner), approve_now=trust, auto=ctx.config.trust.auto
    )
    live_now = read_account_sessions(ctx, owner, include_all=False)
    # Names are unique across accounts: every account that answers is consulted.
    everyone = read_sessions_tolerant(ctx, include_all=False)[0] if ctx.multi else live_now
    others = {
        x.name
        for x in everyone
        if x.live and not (x.session_id == s.session_id and x.account == s.account)
    }
    name = unique_name(request.name or s.name or default_name(work_dir), others)
    # The registry snapshot may be minutes old (a confirmation prompt, an earlier adoption): the
    # turn state is re-read right before anything is signalled.
    current = next((x for x in live_now if x.session_id == s.session_id), None)
    if current is not None and current.state is State.BUSY and not force:
        msg = f"{s.name or s.pid} went mid-turn (busy) meanwhile; wait, or pass --force"
        raise CcError(msg)
    pending = _pending_debug_file(ctx)
    built = _new_argv(ctx, request, name, pending)
    launch = Launch(
        work_dir=work_dir,
        name=name,
        args=("--resume", s.session_id, *built.build()),
        options=built.options(),
        pending=pending,
        account=owner,
        uuid=s.session_id,
        chosen_by="adopt",
        detach=request.detach,
        checked=True,
    )
    # One lock from the check that it is still that process to the record (issue #13 §4).
    with keepalive.session_lock(ctx.paths, s.session_id):
        seen = observe(ctx, s.session_id, owner)
        seen.refuse_unsure(s.name or str(s.pid))
        if seen.where is not Where.EXTERNAL or seen.live is None or seen.live.pid != s.pid:
            msg = (
                f"{s.name or s.pid} is not the process read earlier any more "
                f"({seen.where.value}); nothing was stopped"
            )
            raise CcError(msg)
        ended = stop_process(s.pid or 0, target.start_time, grace=grace, sleep=pacing.sleep)
        notes = [
            *([trust_note] if trust_note else []),
            f"stopped pid {s.pid} ({target.where}): {ended}",
        ]
        started = _launch(ctx, launch, notes, pacing)
    return _finish(ctx, started, pacing)


def legacy_targets(reg: registry.Registry) -> list[AdoptTarget]:
    """The interactive sessions still in a legacy tmux pane (spec §10 step 5)."""
    return [t for t in adopt_targets(reg) if t.legacy]


def write_manifest(path: Path, entries: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


def manifest_entry(target: AdoptTarget) -> dict[str, object]:
    s = target.session
    return {
        "where": target.where,
        "pid": s.pid,
        "uuid": s.session_id,
        "name": s.name,
        "cwd": s.cwd,
        "busy": s.state is State.BUSY,
        "result": "pending",
    }


def drain_legacy(  # ruff: ignore[too-many-arguments] one keyword per `adopt --all-legacy` flag
    ctx: Context,
    manifest: Path,
    *,
    retry: bool = False,
    force: bool = False,
    trust: bool = False,
    grace: float = STOP_GRACE,
    pacing: Pacing = Pacing(),
) -> list[dict[str, object]]:
    """Adopt every legacy-pane session, one at a time, recording each in the manifest FIRST.

    Mid-turn sessions are skipped (`--retry` later re-reads the manifest and takes the ones still
    pending). A session in a folder that is not approved is left running and recorded as
    `pending: …` with the reason, so `--retry` (after approving it, or with `--trust`) takes it.
    Nothing that is not Claude is touched; the tmux sessions are left to close by hand. With
    `ctx.only`, just that account's sessions are taken; a manifest's others stay as they are.
    """
    reg = ctx.read(with_subagents=False)
    legacy = {t.session.session_id: t for t in legacy_targets(reg)}
    targets = {k: t for k, t in legacy.items() if not ctx.only or t.session.account == ctx.only}
    if retry:
        loaded = json.loads(manifest.read_text(encoding="utf-8"))
        entries = [e for e in loaded if isinstance(e, dict)] if isinstance(loaded, list) else []
    else:
        entries = [manifest_entry(t) for t in targets.values()]
        write_manifest(manifest, entries)
    for entry in entries:
        result = entry.get("result")
        if isinstance(result, str) and result.startswith("adopted"):
            continue
        uuid = str(entry.get("uuid", ""))
        target = targets.get(uuid)
        if target is None and uuid in legacy:
            continue  # another account's
        if target is None:
            entry["result"] = "skipped: no longer in a legacy pane"
        elif target.session.state is State.BUSY and not force:
            entry["result"] = "skipped: busy"
        else:
            try:
                done = adopt_session(
                    ctx,
                    target,
                    NewRequest(detach=True),
                    force=force,
                    trust=trust,
                    grace=grace,
                    pacing=pacing,
                )
            except UntrustedError as error:
                entry["result"] = f"pending: {error}"
            except CcError as error:
                entry["result"] = f"error: {error}"
            else:
                entry["result"] = f"adopted {done.session.id} ({done.outcome})"
        write_manifest(manifest, entries)
    return entries


# --- doctor ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    """`cc doctor`'s findings: every line, and the ones that are problems."""

    lines: tuple[str, ...]
    problems: tuple[str, ...]


def _claude_version(ctx: Context) -> str:
    try:
        return ctx.claude.run("--version", timeout=10.0).stdout.strip() or "(no output)"
    except SourceUnreadableError as error:
        return str(error)


def _daemon_line() -> tuple[str, bool]:
    try:
        lines = process_tree.command_lines()
    except SourceUnreadableError as error:
        return f"daemon: {error}", True
    daemons = [pid for pid, args in lines.items() if "claude" in args and " daemon" in args]
    if daemons:
        return f"daemon: running (pid {', '.join(map(str, daemons))})", False
    return "daemon: not running (it starts with the first `--bg` session)", False


def keepalive_account(ctx: Context, entry: Keepalive) -> Account | None:
    """The account a keepalive entry runs on: its `account`, else the home account."""
    if ctx.config.accounts is None:
        return None
    return accounts.get(ctx.config, entry.account or ctx.config.accounts.home.name)


def _jobs_of(ctx: Context, account: Account | None) -> jobs.JobsRead:
    if account is None:
        return jobs.read_jobs_dir(ctx.paths.claude_folder / "jobs")
    return jobs.read_jobs_dir(accounts.claude_paths(ctx.config, account, ctx.paths.home).jobs)


def _keepalive_lines(
    ctx: Context, reg: registry.Registry, read: jobs.JobsRead
) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    bindings = keepalive.read_bindings(ctx.paths)
    home_read = read
    for entry in ctx.config.keepalive:
        owner = keepalive_account(ctx, entry)
        read = _jobs_of(ctx, owner) if owner is not None and not owner.home else home_read
        binding = bindings.get(entry.key)
        paused = keepalive.is_paused(ctx.paths, entry.key)
        if binding is None:
            out.append(
                (f"keepalive {entry.key}: not bound to a session yet (supervise binds it)", True)
            )
            continue
        live = [
            s
            for s in reg.sessions
            if s.background and s.live and s.session_id == binding.session_id
        ]
        if not live:
            state = "paused" if paused else "no live session"
            out.append((f"keepalive {entry.key}: bound to {binding.id}, {state}", not paused))
            continue
        s = live[0]
        if owner is not None and s.account != owner.name:
            out.append(
                (f"keepalive {entry.key}: bound to {s.id} on {s.account}, not {owner.name}", True)
            )
            continue
        pinned = s.id in read.pins or s.session_id in read.pins
        job = read.jobs.get(s.id)
        drift = entry_drift(entry, job.respawn_flags if job is not None else ())
        line = f"keepalive {entry.key}: {s.id} {s.state.value}, pinned={'yes' if pinned else 'NO'}"
        if paused:
            line += ", PAUSED"
        if drift:
            line += f", {drift}"
            if job is not None and job.respawn_flags_valid:
                line += f"; {_drift_fix(ctx, s, job)}"
        out.append((line, not pinned or bool(drift)))
    out.append(_supervisor_line(ctx))
    return out


def _supervisor_line(ctx: Context) -> tuple[str, bool]:
    """What the supervisor last decided, from its state file; a stale file is a problem."""
    state = ctx.paths.log_dir / "supervise-state.json"
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return (
            "supervisor: never ran (no state file); pending crew mail will not be delivered",
            bool(ctx.config.keepalive),
        )
    except ValueError:
        return f"supervisor: {state} is not JSON", True
    at = data.get("at") if isinstance(data, dict) else None
    decisions = data.get("decisions", {}) if isinstance(data, dict) else {}
    age = time.time() - at if isinstance(at, int | float) else None
    summary = (
        ", ".join(f"{k}={v.get('action')}" for k, v in decisions.items() if isinstance(v, dict))
        or "no decisions"
    )
    if age is None:
        return "supervisor: state file has no timestamp", True
    return (
        f"supervisor: last tick {age:.0f}s ago ({summary})"
        + ("; pending crew mail will not be delivered while stopped" if age > 4 * 15 else ""),
        age > 4 * 15,
    )


def _unknown_label(s: Session) -> str:
    if s.kind not in {"background", "interactive"}:
        return f"kind={s.kind or '?'}"
    return s.status or "no status"


def doctor(ctx: Context) -> Report:
    """Versions, the daemon, every source's status, keepalive pins and flags, shadowing, legacy."""
    lines: list[str] = [f"ccs: {__version__}", f"claude: {_claude_version(ctx)}"]
    problems: list[str] = []

    def add(line: str, *, problem: bool = False) -> None:
        lines.append(line)
        if problem:
            problems.append(line)

    line, bad = _daemon_line()
    add(line, problem=bad)
    reg = ctx.read(include_all=True, with_transcripts=True)
    for name, status in reg.sources.items():
        add(f"source {name}: {status}", problem=status.startswith("cannot read"))
    unknown = sorted({_unknown_label(s) for s in reg.sessions if s.state is State.UNKNOWN})
    if unknown:
        add(f"unknown status values seen: {', '.join(unknown)} (mapped to `unknown`)", problem=True)
    read = _jobs_of(ctx, None)
    add(
        f"claude jobs: {read.status}; pins: {', '.join(read.pins) or 'none'}",
        problem=read.status.startswith("cannot"),
    )
    findings = (
        *_keepalive_lines(ctx, reg, read),
        *_sessions_lines(ctx, reg),
        *_unattached_lines(ctx, reg),
        *_phone_link_lines(ctx, reg),
        *_tmux_lines(ctx, reg),
        *_version_lines(ctx, reg),
    )
    for line, bad in findings:
        add(line, problem=bad)
    found = shutil.which("cc")
    add(f"cc on PATH: {found or 'none'}", problem=bool(found) and found != "/usr/bin/cc")
    legacy = legacy_targets(reg)
    add(f"legacy tmux: {len(legacy)} Claude session(s) left in panes", problem=bool(legacy))
    left = worktrees.leftovers(
        {s.cwd for s in reg.sessions}, {s.cwd for s in reg.sessions if s.live}
    )
    add(f"worktrees with no live session: {len(left)} (remove with `git worktree remove`)")
    for leftover in left:
        add(f"  {leftover.describe()}")
    for line, bad in (*_room_doctor_lines(ctx), *_throttle_doctor_lines(ctx)):
        add(line, problem=bad)
    add(f"config: {ctx.config.path or 'defaults (no file)'}")
    for line, bad in (
        _account_doctor_lines(ctx, reg.running_jobs) if ctx.multi else _single_account_lines(ctx)
    ):
        add(line, problem=bad)
    return Report(lines=tuple(lines), problems=tuple(problems))


def _unattached_lines(ctx: Context, reg: registry.Registry) -> list[tuple[str, bool]]:
    """Starts that were killed outright (issue 316): made to be attached to, never were.

    Only a record carrying the mark a start leaves (and removes when the person attaches, or when
    it was started detached), a session that runs, that nobody is attached to and that has no
    message from anyone. Nothing is stopped: each line says the command that does.
    """
    try:
        records = sessions.read(ctx.paths)
    except SourceUnreadableError:
        return []  # `_sessions_lines` says so
    home = _home_name(ctx)
    out: list[tuple[str, bool]] = []
    for uuid, record in sorted(records.items()):
        if not record.unattached or record.conflict:
            continue
        found = [
            s
            for s in reg.sessions
            if s.session_id == uuid and s.live and s.account == record.owner(home)
        ]
        if not found:
            continue
        session = found[0]
        if _attached_of(reg, session) != () or reg.messages.get(session.ref, ("", ""))[1]:
            continue  # attached, or unreadable, or someone has written to it
        out.append(
            (
                (
                    f"started to be attached to, never was: {session.name or uuid} ({uuid}), "
                    f"started {record.unattached}, no message: `ccs stop {uuid}` stops it"
                ),
                False,
            )
        )
    return out


PHONE_LINK_GRACE = (
    120.0  # seconds a process may take to record its link; younger ones are not judged
)


def _phone_link_lines(ctx: Context, reg: registry.Registry) -> list[tuple[str, bool]]:
    """One line when Remote Control is on for running sessions and Claude records no link field.

    Judged from each running background session's process file: a link, a null field (Remote
    Control turned off: not counted) or no field at all (no link recorded). It says nothing when
    any session has a link, and nothing when any cannot be judged (the session list, the saved
    flags or the process file unreadable, no start time, or a process under the grace), so that it
    never claims a fault it cannot see.
    """
    if any(
        status != "ok" for name, status in reg.sources.items() if name.startswith(AGENTS_SOURCE)
    ):
        return []
    reads: dict[str, jobs.JobsRead] = {}
    now = time.time()
    missing = 0
    for s in reg.sessions:
        if not (s.background and s.live):
            continue
        read = reads.setdefault(s.account, _jobs_of(ctx, ctx.account(s.account)))
        job = read.jobs.get(s.id)
        if job is None or not job.respawn_flags_valid:
            return []
        if not any(flag.split("=", 1)[0] == "--remote-control" for flag in job.respawn_flags):
            continue
        found = process_file.recorded(_claude_dir(ctx, s), s.pid or 0, s.session_id)
        if found is None or now - found.started < PHONE_LINK_GRACE or found.bridge == "link":
            return []
        missing += found.bridge == "absent"
    if not missing:
        return []
    message = (
        f"phone links: Remote Control is on for {missing} running session(s) but Claude records "
        "no phone link for any of them (no `bridgeSessionId` in their process files), so the phone "
        "app cannot reach them (Claude may have changed its process files); `ccs new` ends as RC "
        "pending"
    )
    return [(message, True)]


def _room_doctor_lines(ctx: Context) -> list[tuple[str, bool]]:
    rooms = importlib.import_module("agent_sessions.crew.rooms")
    try:
        return [(f"empty room older than 7 days: {room}", False) for room in rooms.empty_old(ctx)]
    except CcError as error:
        return [(f"rooms: {error}", True)]


def _throttle_doctor_lines(ctx: Context) -> list[tuple[str, bool]]:
    """Damaged send limit files, read-only; only `ccs crew repair` changes one."""
    mailbox = importlib.import_module("agent_sessions.crew.mailbox")
    return [
        (f"send limit file {path}: {text}", True) for path, text in mailbox.damaged_throttles(ctx)
    ]


ORPHANS_SHOWN = 5


def _sessions_lines(ctx: Context, reg: registry.Registry) -> list[tuple[str, bool]]:
    """sessions.json (issue #13 §6): readable, conflicts, orphans, accounts, two writers."""
    try:
        records = sessions.read(ctx.paths)
    except SourceUnreadableError as error:
        return [(f"sessions.json: {error}", True)]
    home = _home_name(ctx)
    out: list[tuple[str, bool]] = [
        (f"sessions.json: {len(records)} managed conversation(s)", False)
    ]
    cycles, missing = lineage.problems(records)
    live = {s.session_id for s in reg.sessions if s.live and s.session_id}
    crew_orphans = sorted(
        uuid
        for uuid, record in records.items()
        if not record.conflict
        and record.crew
        and record.crew.parent
        and not record.crew.independent
        and (uuid in missing or record.crew.parent not in live)
    )
    out.append((f"crew orphans: {len(crew_orphans)}", any(uuid in live for uuid in crew_orphans)))
    if crew_orphans:
        out.append(
            (
                f"crew orphan parents: {', '.join(crew_orphans)} (see `ccs crew tree`)",
                any(uuid in live for uuid in crew_orphans),
            )
        )
    if cycles:
        out.append((f"crew lineage cycle: {', '.join(cycles)}", True))
    out.extend(
        (f"sessions.json: {uuid} was recorded on {', '.join(r.conflict)}; refused", True)
        for uuid, r in records.items()
        if r.conflict
    )
    known = {(s.account, s.session_id) for s in reg.sessions}
    orphans = sorted(
        uuid for uuid, r in records.items() if not r.conflict and (r.owner(home), uuid) not in known
    )
    if orphans:
        more = len(orphans) - ORPHANS_SHOWN
        shown = ", ".join(orphans[:ORPHANS_SHOWN]) + (f" and {more} more" if more > 0 else "")
        out.append((f"sessions.json: no job or transcript left for {shown}", False))
    if ctx.multi:
        configured = {a.name for a in accounts.table(ctx.config).accounts}
        gone = sorted({r.owner(home) for r in records.values()} - configured - {""})
        if gone:
            out.append(
                (f"sessions.json names accounts no longer configured: {', '.join(gone)}", True)
            )
    bound = {b.session_id for b in keepalive.read_bindings(ctx.paths).values()}
    out.extend(
        (f"sessions.json: keepalive session {uuid} resumes on {r.backend}, not bg (warning)", False)
        for uuid, r in records.items()
        if uuid in bound and r.backend != sessions.BG
    )
    return out


SUSPENDED_BANNER = "Claude Code has been suspended"


def _uptime(seconds: float) -> str:
    """`3d 4h`, `5h 02m`, `7m`: how long a process has run."""
    minutes = max(int(seconds // 60), 0)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {mins:02d}m" if hours else f"{mins}m"


def _tmux_lines(ctx: Context, reg: registry.Registry) -> list[tuple[str, bool]]:
    """The agents server (issue #13 §6): answers, managed per account, external panes, problems."""
    server = agents_server(ctx)
    head = f"tmux -L {server.name}"
    try:
        panes = server.panes()
    except SourceUnreadableError as error:
        return [(f"{head}: cannot read ({error})", True)]
    if panes is None:
        return [(f"{head}: not running", False)]
    records = _records_or_none(ctx.paths)
    home = _home_name(ctx)
    try:
        info = server.info()
    except SourceUnreadableError:
        info = None  # `panes` answered a moment ago: the pid is only missing, not a problem
    running = f"pid {info.pid}, up {_uptime(time.time() - info.started)}; " if info else ""
    claude_pids = {s.pid: s for s in reg.sessions if s.pid is not None and not s.background}
    # A pane is cc's by the tmux session it sits in (named for a recorded conversation), not by
    # its tag: `ccs new` run from inside a pane once tagged the wrong pane (issue #117).
    by_name = {tmux.session_name(uuid): uuid for uuid in records}
    ours = [(p, records[by_name[p.session]]) for p in panes if p.session in by_name]
    accounts_ = Counter(r.owner(home) for p, r in ours if not p.dead)
    counts = ", ".join(f"{name or 'home'}: {n}" for name, n in sorted(accounts_.items()))
    per = f" ({counts})" if ctx.multi and accounts_ else ""
    external = [p for p in panes if p.pid in claude_pids and p.session not in by_name]
    summary = (
        f"{head}: {server.socket}, answers; {running}{sum(accounts_.values())} managed session(s)"
        f"{per}, {len(external)} external claude pane(s)"
    )
    out: list[tuple[str, bool]] = [(summary, False)]
    for pane, record in ours:
        out.extend(_pane_findings(ctx, server, pane, record, claude_pids))
    return out


def _pane_findings(
    ctx: Context,
    server: tmux.Server,
    pane: tmux.Pane,
    record: sessions.Record,
    claude_pids: dict[int, Session],
) -> list[tuple[str, bool]]:
    """One cc pane's problems: died, on the wrong account, suspended by Ctrl+Z."""
    head = f"tmux -L {server.name}: {pane.session}"
    if pane.dead:
        return [(f"{head}: pane {pane.id} died, exit {pane.dead_status}", False)]
    out: list[tuple[str, bool]] = []
    owner = record.owner(_home_name(ctx))
    listed = claude_pids.get(pane.pid)
    if ctx.multi and listed is not None and listed.account != owner:
        out.append((f"{head} runs as {listed.account}, not {owner}", True))
    # A Ctrl+Z suspend leaves claude in `S`, not `T` (its process group is orphaned; spike Z):
    # the banner on its screen is the evidence.
    suspended = process_tree.state(pane.pid).startswith("T")
    if not suspended:
        try:
            suspended = SUSPENDED_BANNER in server.capture(pane.id, start="-5")
        except SourceUnreadableError:
            suspended = False
    if suspended:
        out.append((f"{head} is suspended (Ctrl+Z); `ccs restart {record.name}` (warning)", False))
    return out


def _version_lines(ctx: Context, reg: registry.Registry) -> list[tuple[str, bool]]:
    """Which claude version each running session runs (`<account dir>/sessions/<pid>.json`)."""
    versions: Counter[str] = Counter()
    for s in reg.sessions:
        if s.pid is None or s.kind not in {"background", "interactive"}:
            continue
        version = process_file.read_process(_claude_dir(ctx, s), s.pid).get("version")
        versions[version if isinstance(version, str) else "unknown"] += 1
    if not versions:
        return []
    shown = ", ".join(f"{n} on claude {v}" for v, n in sorted(versions.items()))
    return [(f"running sessions: {shown}; installed {_claude_version(ctx)}", False)]


def _mcp_finding(prefix: str, global_config: Path) -> tuple[str, bool]:
    """Whether `cc` is registered, and a problem when it runs anything but the PATH ccs (#44)."""
    head = f"{prefix}cc MCP server registered"
    try:
        current = registered_command(global_config)
    except CcError:
        return f"{head}: cannot tell", False
    if current is None:
        return f"{head}: no", False
    wanted = aliases.path_ccs()
    if wanted is None or current == [str(wanted), "mcp"]:
        return f"{head}: yes", False
    hint = "re-run `ccs mcp install`; running sessions keep the old one until restarted"
    found, path_command = shlex.join(current), shlex.join([str(wanted), "mcp"])
    return f"{head}: runs {found}, not {path_command} ({hint})", True


def _account_uuid(global_config: Path) -> str:
    """`oauthAccount.accountUuid`, one field, compared only with job bridge owners."""
    data = read_small_json(global_config, LOGIN_LIMIT)
    oauth = data.get("oauthAccount") if isinstance(data, dict) else None
    value = oauth.get("accountUuid") if isinstance(oauth, dict) else None
    return value if isinstance(value, str) else ""


BRIDGE_DIFFERS = "differs (a job's Remote Control runs as another login)"


def _bridge_line(
    ctx: Context, account: Account, global_config: Path, running: frozenset[str]
) -> tuple[str, bool]:
    """Whether the jobs running now (`running`: their ids) have Remote Control on this login.

    Only those jobs' own files are read, by id, never the jobs folder: a stopped job keeps the
    owner it had, and an old or hostile file must cost nothing. A job not known to run is not
    counted either.
    """
    base = accounts.claude_paths(ctx.config, account, ctx.paths.home).jobs
    owners: set[str] = set()
    for job_id in sorted(running):
        owner = _job_owner(base, job_id)
        if owner:
            owners.add(owner)
    mine = _account_uuid(global_config)
    prefix = f"account {account.name}: bridge owner"
    if not owners or not mine:
        return f"{prefix}: unknown", False
    if owners == {mine}:
        return f"{prefix}: matches", False
    return f"{prefix}: {BRIDGE_DIFFERS}", True


def _job_owner(base: Path, job_id: str) -> str:
    """The account a running job's Remote Control runs as, from its own file only; "" if unknown."""
    if not job_id or "/" in job_id or job_id.startswith("."):
        return ""
    record = read_small_json(base / job_id / "state.json", JOB_LIMIT)
    owner = record.get("bridgeOwnerAccountUuid") if isinstance(record, dict) else None
    return owner if isinstance(owner, str) else ""


def bridge_problem(ctx: Context, account: Account, running: dict[str, frozenset[str]]) -> str:
    """`ccs doctor`'s bridge-owner line for `account` when it differs, else "".

    `running` is what a listing the caller already read says runs (`registry.running_jobs`), so
    this makes no `claude` call. Whatever cannot be read says nothing; this only adds a warning.
    """
    try:
        paths = accounts.claude_paths(ctx.config, account, ctx.paths.home)
        line, problem = _bridge_line(
            ctx, account, paths.global_config, running.get(account.name, frozenset())
        )
    except (CcError, OSError, ValueError):
        return ""
    return line if problem else ""


def bridge_problems(ctx: Context, running: dict[str, frozenset[str]]) -> list[str]:
    """`bridge_problem` for every account, the lines there are."""
    lines = (bridge_problem(ctx, a, running) for a in accounts.table(ctx.config).accounts)
    return [line for line in lines if line]


def started_bridge_note(ctx: Context, account: Account, job_id: str) -> str:
    """After a launch: the warning when the new session's Remote Control is on another login.

    It reads that one job's file, and the account's login file, once each, safely
    (`read_small_json`); it never scans the other jobs, waits, or makes a `claude` call. The
    session has started, so nothing here may fail it: any error at all gives no note.
    """
    try:
        paths = accounts.claude_paths(ctx.config, account, ctx.paths.home)
        owner = _job_owner(paths.jobs, job_id)
        mine = _account_uuid(paths.global_config)
    except Exception:  # ruff: ignore[blind-except] a note after a start never fails it, whatever the file holds
        return ""
    if not owner or not mine or owner == mine:
        return ""
    return f"account {account.name}: bridge owner: {BRIDGE_DIFFERS}"


Finding = tuple[str, bool]  # a doctor line, and whether it is a problem


def _login_lines(
    account: Account, home: Path, status: accounts.AuthStatus | str, pinned: dict[str, str] | None
) -> list[Finding]:
    name = account.name
    if isinstance(status, str):
        return [(f"account {name}: login: cannot read ({status})", True)]
    if not status.logged_in:
        return [(f"account {name}: login: not logged in; `ccs account login {name}`", True)]
    out: list[Finding] = [
        (f"account {name}: login: {status.auth_method}, {status.subscription_type or '?'}", False)
    ]
    problems = accounts.identity_problems(account, home, status, pinned)
    out.extend((f"account {problem}", True) for problem in problems)
    out.append(
        (f"account {name}: fingerprint: {accounts.fingerprint_state(status, pinned)}", False)
    )
    return out


def _one_account_lines(
    ctx: Context,
    account: Account,
    status: accounts.AuthStatus | str,
    pinned: dict[str, str] | None,
    running: frozenset[str],
) -> list[Finding]:
    home = ctx.paths.home
    table = accounts.table(ctx.config)
    paths = accounts.claude_paths(ctx.config, account, home)
    label = f" ({account.label})" if account.label else ""
    out: list[Finding] = [
        (f"account {account.name}{label}: {accounts.account_dir(account, home)}", False)
    ]
    out.extend(_login_lines(account, home, status, pinned))
    out.extend((f"account {p}", True) for p in accounts.entry_problems(account, home))
    out.extend(
        (f"account {account.name}: shared {item}: {state}", state == "diverged")
        for item, state in accounts.share_state(account, table, home).items()
        if state != "ok"
    )
    out.append((f"account {account.name}: global config: {paths.global_config}", False))
    out.append(_mcp_finding(f"account {account.name}: ", paths.global_config))
    out.append(_bridge_line(ctx, account, paths.global_config, running))
    return out


def _override_findings(ctx: Context, now: datetime) -> list[Finding]:
    try:
        raw = accounts.read_override(ctx.paths)
    except accounts.OverrideError as error:
        return [(f"default override: {error}", True)]
    if raw is None:
        return []
    if not raw.active(now):
        return [("default override: expired (ignored; the next `account use` removes it)", False)]
    if raw.target not in accounts.table(ctx.config).names():
        return [(f"default override: names {raw.target!r}, which is not configured", True)]
    out: list[Finding] = [(f"default override: {raw.describe()}", False)]
    if raw.until is None and now - raw.set_at > accounts.OVERRIDE_WARN_AGE:
        out.append(("default override: set over 24 h ago with no end; `--clear` ends it", True))
    return out


def _environment_findings(ctx: Context) -> list[Finding]:
    table = accounts.table(ctx.config)
    environ = os.environ  # ruff: ignore[banned-api] reporting what cc's own environment holds
    out: list[Finding] = [
        (f"environment: {name} is set; launches are refused while it is", True)
        for name in accounts.credential_vars(environ)
    ]
    caller = environ.get("CLAUDE_CONFIG_DIR")
    if caller is not None:
        home = ctx.paths.home
        match = next(
            (a.name for a in table.accounts if accounts.config_dir(a, home) == caller), "no account"
        )
        out.append((f"CLAUDE_CONFIG_DIR: {caller} (called from {match}; never passed on)", False))
    return out


def _single_account_lines(ctx: Context) -> list[Finding]:
    """With no `[accounts]`: the Claude folder in use, then its MCP registration."""
    return [*_claude_folder_lines(ctx), _mcp_finding("", ctx.paths.claude_json)]


def _claude_folder_lines(ctx: Context) -> list[Finding]:
    """With no `[accounts]`: which Claude folder this ccs uses, and why (issue #242).

    A ccs started without `CLAUDE_CONFIG_DIR` (the launchd supervisor, a hook, an MCP server
    another program started) reads `~/.claude`, not the folder the owner's shell names. Nothing
    here carries the variable across; `[accounts]` is the way to name a folder for every caller.
    """
    paths = ctx.paths
    found = folder.resolve(paths.home, ambient_env())
    out: list[Finding] = [(f"claude folder: {found.path} ({found.why})", found.ignored)]
    out.append((f"claude global config: {paths.claude_json}", False))
    if found.from_env:
        note = (
            f"claude folder: only a ccs that has {folder.ENV} set uses it; the supervisor, "
            "hooks and the MCP server read ~/.claude when started without it"
        )
        out.append((note, False))
    return out


def _account_doctor_lines(ctx: Context, running: dict[str, frozenset[str]]) -> list[Finding]:
    """Issue #14 §9: each account's login, directory, fingerprint, links, MCP, then the rest."""
    table = accounts.table(ctx.config)
    home = ctx.paths.home
    out: list[Finding] = [(f"accounts: {p}", True) for p in accounts.physical_problems(table, home)]
    try:
        pins = accounts.read_pins(ctx.paths)
    except CcError as error:
        out.append((str(error), True))
        pins = {}

    def status_of(account: Account) -> accounts.AuthStatus | str:
        try:
            return accounts.auth_status(ctx.claude_for(account), home)
        except CcError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=len(table.accounts)) as pool:
        statuses = list(pool.map(status_of, table.accounts))
    for account, status in zip(table.accounts, statuses, strict=True):
        shown = _one_account_lines(
            ctx, account, status, pins.get(account.name), running.get(account.name, frozenset())
        )
        out.extend(shown)
    seen = [p["fingerprint"] for p in pins.values() if p.get("fingerprint")]
    if len(seen) != len(set(seen)):
        out.append(("accounts: two accounts are pinned to the same login", True))
    out.extend(_override_findings(ctx, datetime.now(tz=UTC)))
    out.extend(_environment_findings(ctx))
    return out


# --- peek, send, rename (spec §9) -----------------------------------------------------------------

WAIT_IDLE_CAP = 600.0
ATTACH_WAIT = 15.0  # seconds for `claude attach` to draw a prompt the parser recognises
CONFIRM_WAIT = 10.0  # seconds for the typed text to be accepted or queued


@dataclass(frozen=True)
class Peek:
    """A session's screen, from `claude logs`, rendered."""

    session: Session
    rows: tuple[str, ...]
    raw: str
    view: view.View
    # The rendered screen itself (its cells' colours): what `ccs peek --color` and the picker's
    # preview draw. Not part of any JSON shape.
    rendered: screen.Screen | None = field(default=None, repr=False, compare=False)
    phone_link: str | None = None  # the session's own Remote Control link (`phone_link`)

    def as_dict(self) -> dict[str, object]:
        """Deprecated: 0.10's shape, kept one release for API compatibility; use `result`.

        `result` is what `ccs peek --json` and MCP give.
        """
        return {
            "id": self.session.id,
            "name": self.session.name,
            "state": self.session.state.value,
            "rows": list(self.rows),
            "view": self.view.as_dict(),
        }

    def result(self, row: Row, sources: dict[str, str]) -> dict[str, object]:
        """The screen, with `row` and `sources` (`session_row`) as `session_result` gives them.

        The top-level `state` is a deprecated copy of `session.state` (the row's), like the ids.
        """
        return {
            **session_result(row, sources),
            "state": row.state.value,
            "rows": list(self.rows),
            "view": self.view.as_dict(),
            "phone_link": self.phone_link,
        }


def peek(ctx: Context, ref: str, *, lines: int = 40) -> Peek:
    """`cc peek`: the screen without attaching, rendered through pyte.

    bg: `claude logs`. tmux: the pane's own screen (`capture-pane`), a dead pane's last one too.
    """
    try:
        session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    except CcError:
        stopped = _stopped_tmux(ctx, ref)  # a dead pane keeps its last screen: the crash evidence
        if stopped is None:
            raise
        return _peek_pane(ctx, stopped, lines)
    return peek_session(ctx, session, lines=lines)


def peek_session(ctx: Context, session: Session, *, lines: int = 40) -> Peek:
    """`peek` for a session the caller already resolved: no second lookup by id."""
    if not session.background:
        return _peek_pane(ctx, session, lines)
    raw = ctx.claude_for(session.account).logs(session.id)
    rendered = screen.render_logs(raw.encode("utf-8", errors="replace"))
    rows = rendered.rows()
    parsed = view.parse_view(rows, rendered.faint())
    return Peek(session, tuple(rows[-lines:]), raw, parsed, rendered, phone_link(ctx, session))


def _stopped_tmux(ctx: Context, ref: str) -> Session | None:
    """A stopped tmux session cc manages, by name, uuid or `agents-<hex>` (from sessions.json)."""
    rows = registry.record_sessions(_records_or_none(ctx.paths), [], _home_name(ctx))
    found = [
        s
        for s in rows
        if ref in {s.name, s.session_id, tmux.session_name(s.session_id)}
        and (not ctx.only or s.account == ctx.only)
    ]
    return found[0] if len(found) == 1 else None


def _pane_of(ctx: Context, session: Session) -> tmux.Pane:
    seen = observe(ctx, session.session_id, ctx.account(session.account))
    seen.refuse_unsure(session.name or session.ref)
    if seen.pane is None:
        msg = f"{session.name or session.ref} has no pane on cc's tmux server"
        raise CcError(msg)
    return seen.pane


def _pane_view(ctx: Context, pane: tmux.Pane, lines: int = 0) -> tuple[screen.Screen, str]:
    """A pane's screen rendered as the terminal shows it, and the captured text."""
    raw = agents_server(ctx).capture(pane.id, start=f"-{lines}" if lines else "0", escapes=True)
    rows = raw.rstrip("\n").split("\n")
    data = "\r\n".join(rows).encode("utf-8", errors="replace")
    height = max(pane.height, len(rows) + 1)
    return screen.render(data, columns=pane.width, lines=height), raw


def _peek_pane(ctx: Context, session: Session, lines: int) -> Peek:
    rendered, raw = _pane_view(ctx, _pane_of(ctx, session), lines)
    rows = rendered.rows()
    parsed = view.parse_view(rows, rendered.faint())
    return Peek(session, tuple(rows[-lines:]), raw, parsed, rendered, phone_link(ctx, session))


def keepalive_entry(ctx: Context, session: Session) -> Keepalive | None:
    """The `[[keepalive]]` entry this session is bound to (spec §5: by key → id, never by name)."""
    bindings = keepalive.read_bindings(ctx.paths)
    return keepalive.entry_for(ctx.config.keepalive, bindings, session, home=_home_name(ctx))


def is_keepalive(ctx: Context, session: Session) -> bool:
    return keepalive_entry(ctx, session) is not None


def attached_clients(session: Session) -> list[int]:
    """The pids of `claude attach <id|uuid|name>` clients for this session (spec S4: argv, via ps).

    Raises AttachUnknownError when `ps` cannot be read: "cannot tell" is never "nobody attached"
    (issue #78), so a gate refuses unless forced and the supervisor assumes a terminal.
    """
    try:
        lines = process_tree.command_lines()
    except SourceUnreadableError as error:
        msg = f"cannot tell whether a terminal is attached ({error}); --force overrides"
        raise AttachUnknownError(msg) from error
    try:  # ccs's own clients (a concurrent send's) are not terminals; checked against ps
        table: process_tree.ProcessTable | None = process_tree.read_process_table()
    except SourceUnreadableError:
        table = None
    helpers = attach_pty.helper_pids(table)
    return registry.clients_of(session, process_tree.attach_clients(lines, helpers))


def tmux_clients(ctx: Context, session: Session) -> list[int]:
    """The pids of the terminals attached to this session's tmux session (issue #79).

    The listing's read (`Server.clients`, one `list-clients`). Raises AttachUnknownError when it
    fails: "cannot tell" is never "nobody attached", so a gate refuses unless forced.
    """
    try:
        clients = agents_server(ctx).clients()
    except SourceUnreadableError as error:
        msg = f"cannot tell whether a terminal is attached ({error}); --force overrides"
        raise AttachUnknownError(msg) from error
    return [c.pid for c in clients.get(tmux.session_name(session.session_id), ())]


def describe_clients(ctx: Context, pids: list[int]) -> str:
    """`iTerm, pid 64658; tmux:cc, pid 1234`: where each attach client runs, read now.

    Just the pids (`pid 1, 2`) when the process table cannot be read.
    """
    try:
        table = process_tree.read_process_table()
    except SourceUnreadableError:
        return f"pid {', '.join(map(str, pids))}"
    panes = legacy_tmux.pane_pids(legacy_tmux.read_servers(ctx.tmux_dir))
    return "; ".join(
        f"{process_tree.client_where(table.place(pid, panes))}, pid {pid}" for pid in pids
    )


@dataclass(frozen=True)
class SendRequest:
    """`cc send`'s inputs."""

    text: str
    enter: bool = True
    force: bool = False
    wait_idle: float | None = None  # seconds to wait for `idle` before the gate (CLI only)
    label: str = ""
    # Also when a terminal is attached, putting aside what its input box holds. None: the config's
    # `[send] while_attached`. `force` alone skips the check and none of this care is taken.
    while_attached: bool | None = None


@dataclass(frozen=True)
class SendResult:
    session: Session
    text: str
    before: view.View
    after: view.View
    confirmed_by: str  # "input empty + busy" | "queued" | "typed, not submitted"
    attached: str = ""  # where a terminal was attached, when it was sent all the same
    notice: str = ""  # then: what the sender should know and check


def _gate_state(session: Session) -> None:
    """Spec §6/§9: idle and busy go ahead; waiting, shell, stopped, unknown are refused."""
    state = session.state
    if state in {State.IDLE, State.BUSY}:
        return
    reasons = {
        State.WAITING: "it is waiting on a permission prompt or a question; `cc peek` shows which",
        State.SHELL: "it is in shell (!) mode, where the text would run as a command",
    }
    reason = reasons.get(
        state,
        f"its state is {state.value}; resume it first"
        if not session.live
        else f"its state is {state.value}",
    )
    msg = f"not sending to {session.name or session.ref}: {reason}"
    raise CcError(msg)


def _wait_idle(ctx: Context, session: Session, seconds: float, pacing: Pacing) -> Session:
    deadline = time.monotonic() + min(seconds, WAIT_IDLE_CAP)
    current = session
    while current.state is not State.IDLE and time.monotonic() < deadline:
        pacing.sleep(pacing.poll)
        # By its ref (short id, else conversation id), never `id` alone: a tmux row has none. Only
        # among its own account's sessions: another account can hold the same id.
        own = [s for s in read_sessions(ctx, include_all=False) if s.account == session.account]
        current = resolve_session(ctx, session.ref, own)
    return current


def _view_of(attachment: attach_pty.Attachment) -> view.View:
    return view.parse_view(attachment.rows(), attachment.screen.faint())


def _confirmed(  # ruff: ignore[too-many-arguments] the evidence a confirmation may rest on
    ctx: Context,
    session: Session,
    text: str,
    attachment: attach_pty.Attachment,
    *,
    before: view.View,
    pacing: Pacing,
    expect: Callable[[], bool] | None = None,
) -> tuple[view.View, str]:
    """Spec §9 step 5: evidence attributable to THIS submission, never the unchanged screen.

    The text shown as queued; or the input empty again and a turn that started now (the session
    was idle before and is busy after); or, for a command, the effect `expect` checks for (a
    rename's new name). A session that was already busy with an empty box proves nothing by
    staying that way.
    """
    deadline = time.monotonic() + pacing.confirm_wait
    while True:
        attachment.drain(deadline=deadline)
        after = _view_of(attachment)
        if expect is not None:
            # A command's proof is its effect and nothing else: a queue or a turn says nothing
            # about whether `/rename` (or any slash command) took.
            if expect():
                return after, "effect observed"
        elif after.recognised and after.input_empty:
            newly_queued = [q for q in after.queued if q not in before.queued]
            if newly_queued and view.contains(newly_queued, text):
                return after, "queued"
            if before.kind is view.IDLE and (after.kind is view.BUSY or _is_busy(ctx, session)):
                return after, "input empty + busy"
        if time.monotonic() >= deadline:
            msg = (
                f"typed into {session.name or session.ref} but could not confirm it was accepted "
                f"(view: {after.kind}, input empty: {after.input_empty})"
            )
            raise NotConfirmedError(msg)
        pacing.sleep(pacing.poll)


def _is_busy(ctx: Context, session: Session) -> bool:
    try:
        listed = read_sessions(ctx, include_all=False)
    except CcError:
        return False
    return any(
        s.session_id == session.session_id
        and s.account == session.account
        and s.live
        and s.state is State.BUSY
        for s in listed
    )


@contextlib.contextmanager
def _typing_may_have_started() -> Generator[None]:
    """Distinguish a safe gate refusal from an error during or after typing.

    Any error, not only ccs's own: the text may have landed, and a caller that takes a crash for
    "not sent" sends it twice (https://github.com/code-is-magic/agent-sessions/issues/170).
    `NotTypedError` is the exception: nothing was typed, so it stays a plain refusal.
    """
    try:
        yield
    except (NotConfirmedError, NotTypedError):
        raise
    except Exception as error:
        msg = f"typing may have started but delivery could not be confirmed: {error}"
        raise NotConfirmedError(msg) from error


def send_message(
    ctx: Context,
    ref: str,
    request: SendRequest,
    pacing: Pacing = Pacing(),
    expect: Callable[[], bool] | None = None,
) -> SendResult:
    """Deliver a message through a private `claude attach` pty, and confirm it (spec §9).

    Raises:
        CcError: the gate refused (keepalive, state, another terminal attached, the view not
            recognised, a non-empty input box), or the client went away.
        NotConfirmedError: the text was typed but its acceptance could not be verified.
    """
    session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    entry = keepalive_entry(ctx, session)
    if entry is not None and not request.force:
        who = session.name or session.ref
        msg = f"{who} {GATE_KEEPALIVE} {entry.key!r}; --force sends anyway"
        raise CcError(msg)
    if request.wait_idle:  # before the lock: a stop must not wait on someone's turn
        session = _wait_idle(ctx, session, request.wait_idle, pacing)
    with keepalive.session_lock(ctx.paths, session.session_id or session.id):
        return send_message_held(ctx, session, request, pacing, expect)


def send_message_held(
    ctx: Context,
    session: Session,
    request: SendRequest,
    pacing: Pacing = Pacing(),
    expect: Callable[[], bool] | None = None,
) -> SendResult:
    """`send_message` for a caller holding the session's lock (heal, rename, the supervisor).

    The keepalive refusal and `wait_idle` are the caller's; the gate and the confirmation are here.
    A conversation whose record is a conflict, or whose sessions.json cannot be read, is refused
    like every other lifecycle action (issue #13 §1).
    """
    if session.session_id:
        _record_of(ctx, session.session_id, session.name or session.ref)
    session_account(ctx, session)
    _gate_state(session)
    if not session.background:
        return _send_pane(ctx, session, request, pacing, expect)
    shared = _while_attached(ctx, request)
    others = [] if request.force and not shared else attached_clients(session)
    if others and shared:
        where = describe_clients(ctx, others)
        _check_shared(request, where)
        with claims.claimed(ctx.paths, session.session_id), _private_attachment(ctx, session) as a:
            box = _AttachedBox(a)
            if not a.wait_for(lambda _: _view_of(a).recognised, pacing.attach_wait):
                msg = f"`claude attach {session.id}` showed no prompt the parser recognises"
                raise CcError(msg)
            return _send_shared(ctx, _Shared(session, request, where), box, pacing, expect)
    if others:
        msg = (
            f"another {GATE_ATTACHED} {session.name or session.ref} "
            f"({describe_clients(ctx, others)}); the text would land in its view. {ATTACHED_HINT}"
        )
        raise CcError(msg)
    text = _typed_text(request)
    with _private_attachment(ctx, session) as attachment:
        if not attachment.wait_for(lambda _: _view_of(attachment).recognised, pacing.attach_wait):
            msg = (
                f"`claude attach {session.id}` showed no prompt the parser recognises "
                f"within {pacing.attach_wait:g} s"
            )
            raise CcError(msg)
        before = _view_of(attachment)
        if before.kind not in {view.IDLE, view.BUSY}:
            msg = f"not sending: the session shows a {before.kind}"
            raise CcError(msg)
        if not before.input_empty:
            msg = f"not sending: the {GATE_INPUT_TEXT} ({before.input_text!r}); never cleared"
            raise CcError(msg)
        with _typing_may_have_started():
            attachment.paste(text)
            if not request.enter:
                after = _draft_view(attachment, text, pacing)
                return SendResult(session, text, before, after, "typed, not submitted")
            attachment.enter()
            after, how = _confirmed(
                ctx, session, text, attachment, before=before, pacing=pacing, expect=expect
            )
            return SendResult(session, text, before, after, how)


def _typed_text(request: SendRequest) -> str:
    """What is typed: the labelled text without terminal control sequences.

    One of them ends a bracketed paste, and what follows it would be keys pressed in the session.

    Raises:
        CcError: nothing is left to send.
    """
    text = pasteable(request.text)
    if not text.strip():
        msg = "nothing to send: the message is blank"
        raise CcError(msg)
    return f"[{pasteable(request.label)}] {text}" if request.label else text


ATTACHED_HINT = (
    "`--while-attached` (MCP: `while_attached`) sends all the same and keeps what they were "
    "typing; --force just types"
)


def _while_attached(ctx: Context, request: SendRequest) -> bool:
    """Whether to send with care while a terminal is attached: the send's choice, else the config.

    `force` without a choice keeps its own meaning (no check at all), whatever the config says.
    """
    if request.while_attached is not None:
        return request.while_attached
    return ctx.config.send.while_attached and not request.force


def _check_shared(request: SendRequest, where: str) -> None:
    if not request.enter:
        msg = (
            f"a terminal is attached ({where}): text typed without Enter would stay in its input "
            f"box, in place of what they were typing. --force overrides"
        )
        raise CcError(msg)


@dataclass(frozen=True)
class _Shared:
    """A send into a session that someone has open at `where`."""

    session: Session
    request: SendRequest
    where: str


@dataclass(frozen=True)
class _AttachedBox:
    """`shared_box.Box` through a private `claude attach`."""

    attachment: attach_pty.Attachment

    def look(self) -> view.View:
        self.attachment.drain(deadline=time.monotonic() + 1.0)
        return _view_of(self.attachment)

    def paste(self, text: str) -> None:
        self.attachment.paste(text)

    def enter(self) -> None:
        self.attachment.enter()

    def stash(self) -> None:
        self.attachment.stash()


@dataclass(frozen=True)
class _PaneBox:
    """`shared_box.Box` in a pane of cc's tmux server."""

    ctx: Context
    pane: tmux.Pane

    def look(self) -> view.View:
        rendered, _ = _pane_view(self.ctx, self.pane)
        seen = view.parse_view(rendered.rows(), rendered.faint())
        scrolled = agents_server(self.ctx).in_mode(self.pane.id)
        return replace(seen, kind=view.SCROLLED) if scrolled else seen

    def paste(self, text: str) -> None:
        agents_server(self.ctx).paste(self.pane.id, text, enter=False)

    def enter(self) -> None:
        agents_server(self.ctx).keys(self.pane.id, "Enter")

    def stash(self) -> None:
        agents_server(self.ctx).keys(self.pane.id, "C-s")


def _send_shared(
    ctx: Context,
    shared: _Shared,
    box: shared_box.Box,
    pacing: Pacing,
    expect: Callable[[], bool] | None,
) -> SendResult:
    """Send into a box someone else is looking at; their draft is kept (issue #179)."""
    session, request = shared.session, shared.request
    text = _typed_text(request)
    timing = shared_box.Timing(
        pacing.quiet,
        pacing.quiet_wait,
        pacing.key_wait,
        pacing.confirm_wait,
        min(pacing.poll, 0.2),
        pacing.sleep,
    )
    taken = shared_box.take(box, timing)

    def accepted(before: view.View, after: view.View) -> str:
        return _taken_up(ctx, _Sent(session, text, before), after, expect)

    with _typing_may_have_started():
        done = shared_box.submit(box, text, taken, accepted, timing)
    notice = f"A terminal was attached ({shared.where}) while this was sent. {CHECK_NOTICE}"
    if done.draft == shared_box.RESTORED:
        notice += " The draft in its input box was put aside and is back."
    elif done.draft == shared_box.MISSING:
        notice += (
            " The draft in its input box was put aside, and ccs could not confirm that it came "
            "back as it was: check, and tell them that Ctrl+S in an empty box may restore it."
        )
    elif taken.had_stash:
        notice += " They had a draft stashed: claude puts it in the input box now."
    return SendResult(
        session, text, taken.before, done.after, done.how, attached=shared.where, notice=notice
    )


CHECK_NOTICE = (
    "Someone may have been typing, or a prompt come up, at the same moment: check with `peek` that "
    "the message arrived as you wrote it and that everything looks right."
)


@contextlib.contextmanager
def _private_attachment(ctx: Context, session: Session) -> Generator[attach_pty.Attachment]:
    """A `claude attach` of cc's own to a background session, detached on the way out.

    A detach that fails never replaces the outcome: by then the block has returned what it
    confirmed, or raised what went wrong.
    """
    claude = ctx.claude_for(session.account)
    argv = claude.attach_argv(session.id)
    attachment = (
        attach_pty.Attachment.open(argv, env=claude.child_env())
        if ctx.multi
        else attach_pty.Attachment.open(argv)
    )
    try:
        yield attachment
    finally:
        with contextlib.suppress(Exception):
            attachment.detach()


DRAFT_NOT_SHOWN = "typed without Enter, but the input box does not show the text"


def _shows_draft(seen: view.View, text: str) -> bool:
    """Is `text` what the input box holds? Spaces are ignored: the box wraps a word anywhere."""
    return "".join(seen.input_text.split()) == "".join(text.split())


def _draft_view(attachment: attach_pty.Attachment, text: str, pacing: Pacing) -> view.View:
    """The view once the input box shows `text`, typed without Enter; not confirmed otherwise."""
    attachment.wait_for(lambda _: _shows_draft(_view_of(attachment), text), pacing.confirm_wait)
    after = _view_of(attachment)
    if not _shows_draft(after, text):
        raise NotConfirmedError(DRAFT_NOT_SHOWN)
    return after


def _send_pane(
    ctx: Context,
    session: Session,
    request: SendRequest,
    pacing: Pacing,
    expect: Callable[[], bool] | None,
) -> SendResult:
    """Send on tmux (§3 Send): bracketed paste into the pane, confirmed from later captures.

    The same gate as bg: a recognised view with an empty input box, and no client attached to
    the session unless `force` (the text would land in someone's view).
    """
    who = session.name or session.ref
    pane = _pane_of(ctx, session)
    shared = _while_attached(ctx, request)
    pids = [] if request.force and not shared else tmux_clients(ctx, session)
    if pids:
        where = describe_clients(ctx, pids)
        if shared:
            _check_shared(request, where)
            with claims.claimed(ctx.paths, session.session_id):
                box = _PaneBox(ctx, pane)
                return _send_shared(ctx, _Shared(session, request, where), box, pacing, expect)
        msg = (
            f"a {GATE_ATTACHED} {who} in tmux ({where}); the text would land in its view."
            f" {ATTACHED_HINT}"
        )
        raise CcError(msg)
    text = _typed_text(request)

    def look() -> view.View:
        rendered, _ = _pane_view(ctx, pane)
        return view.parse_view(rendered.rows(), rendered.faint())

    before = _ready_view(look(), who)
    with _typing_may_have_started():
        agents_server(ctx).paste(pane.id, text, enter=request.enter)
        deadline = time.monotonic() + pacing.confirm_wait
        while not request.enter:
            after = look()
            if _shows_draft(after, text):
                return SendResult(session, text, before, after, "typed, not submitted")
            if time.monotonic() >= deadline:
                raise NotConfirmedError(DRAFT_NOT_SHOWN)
            pacing.sleep(pacing.poll)
        while True:
            after = look()
            how = _accepted(ctx, _Sent(session, text, before), after, expect)
            if how:
                return SendResult(session, text, before, after, how)
            if time.monotonic() >= deadline:
                msg = (
                    f"pasted into {who} but could not confirm it was accepted "
                    f"(view: {after.kind}, input empty: {after.input_empty})"
                )
                raise NotConfirmedError(msg)
            pacing.sleep(pacing.poll)


def _ready_view(before: view.View, who: str) -> view.View:
    """The send gate on a screen: a recognised idle or busy view with an empty input box."""
    if not before.recognised:
        msg = f"{who}'s pane shows no prompt the parser recognises"
        raise CcError(msg)
    if before.kind not in {view.IDLE, view.BUSY}:
        msg = f"not sending: the session shows a {before.kind}"
        raise CcError(msg)
    if not before.input_empty:
        msg = f"not sending: the {GATE_INPUT_TEXT} ({before.input_text!r}); never cleared"
        raise CcError(msg)
    return before


@dataclass(frozen=True)
class _Sent:
    """What was sent to whom, and the view before it: what a confirmation is judged against."""

    session: Session
    text: str
    before: view.View


def _accepted(
    ctx: Context, sent: _Sent, after: view.View, expect: Callable[[], bool] | None
) -> str:
    """How `after` proves THIS submission was taken (§9 step 5), or "" when it does not yet."""
    if expect is None and not (after.recognised and after.input_empty):
        return ""
    return _taken_up(ctx, sent, after, expect)


def _taken_up(
    ctx: Context, sent: _Sent, after: view.View, expect: Callable[[], bool] | None
) -> str:
    """The proof itself, whatever the input box holds now."""
    session, text, before = sent.session, sent.text, sent.before
    if expect is not None:
        return "effect observed" if expect() else ""
    queued = [q for q in after.queued if q not in before.queued]
    if queued and view.contains(queued, text):
        return "queued"
    if before.kind is view.IDLE and (after.kind is view.BUSY or _is_busy(ctx, session)):
        return "input empty + busy"
    return ""


def rename_session(ctx: Context, ref: str, new_name: str, pacing: Pacing = Pacing()) -> SendResult:
    """`cc rename`: types `/rename NEW` through the send gate; refused for keepalive sessions."""
    session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    entry = keepalive_entry(ctx, session)
    if entry is not None:
        msg = f"{session.name or session.ref} is the keepalive session {entry.key!r}; not renaming"
        raise CcError(msg)
    if not new_name.strip():
        msg = "the new name must not be empty"
        raise CcError(msg)
    wanted = new_name.strip()

    def renamed() -> bool:  # `/rename` is a local command: the proof is the record's new name
        try:
            listed = read_sessions(ctx, include_all=False)
        except CcError:
            return False
        return any(
            s.session_id == session.session_id and s.account == session.account and s.name == wanted
            for s in listed
        )

    with keepalive.session_lock(ctx.paths, session.session_id or session.id):
        result = send_message_held(
            ctx,
            session,
            SendRequest(text=f"/rename {wanted}", while_attached=False),
            pacing,
            expect=renamed,
        )
        if session.session_id:  # the record's name is a cache: the new one, once it shows
            try:
                sessions.update(
                    ctx.paths,
                    session.session_id,
                    lambda r: None if r is None else replace(r, name=wanted),
                )
            except (CcError, OSError) as error:  # the rename itself took
                how = f"{result.confirmed_by}; cc's own record keeps the old name: {error}"
                result = replace(result, confirmed_by=how)
    return result


# --- heal, restart, keep (spec §4.2, §5) ----------------------------------------------------------

HEAL_WAIT = 45.0  # seconds to see a fresh heartbeat after a step (HEAL_GRACE)


@dataclass(frozen=True)
class HealResult:
    session: Session
    step: str  # "respawn" | "type_rc" | "none needed"
    healed: bool
    evidence: str


def _fresh_heartbeat(
    ctx: Context, session: Session, since: float, wait: float, pacing: Pacing
) -> str | None:
    """A heartbeat newer than `since` in the session's debug log, within `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        bridge = read_bridge(debug_log_of(ctx.paths, session), since)
        if bridge is not None and bridge.heartbeat is not None and bridge.heartbeat >= since:
            return f"heartbeat at {bridge.heartbeat:.0f}"
        if time.monotonic() >= deadline:
            return None
        pacing.sleep(pacing.poll)


def heal_session(
    ctx: Context,
    ref: str,
    *,
    force: bool = False,
    wait: float = HEAL_WAIT,
    pacing: Pacing = Pacing(),
) -> HealResult:
    """One rung of the heal ladder (spec §5, D11).

    Respawn when idle and unattached, else type `/remote-control` through the send gate. Healed
    only on a fresh heartbeat; otherwise "cannot verify" (NotConfirmedError, exit 3). bg only.
    When `ps` cannot say whether a terminal is attached it refuses, and `force` takes the
    attached rung (typing disconnects no one).
    """
    session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    if not session.background:
        who = session.name or session.ref
        msg = f"heal is bg-only; `ccs restart {who}` restarts it in tmux (RC reconnects)"
        raise CcError(msg)
    since = (session.started_at_ms or 0) / 1000
    follow_rotation(ctx.paths.log_dir)
    bridge = read_bridge(debug_log_of(ctx.paths, session), since)
    now = time.time()
    if (
        bridge is not None
        and bridge.state == "connected"
        and bridge.heartbeat is not None
        and now - bridge.heartbeat <= HEARTBEAT_STALE
    ):
        return HealResult(
            session,
            "none needed",
            healed=True,
            evidence=f"heartbeat {now - bridge.heartbeat:.0f}s ago",
        )
    try:
        attached = bool(attached_clients(session))
    except AttachUnknownError:
        if not force:
            raise
        attached = True
    with keepalive.session_lock(ctx.paths, session.session_id or session.id):
        if attached or session.state is State.BUSY:
            step = "type_rc"
            if session.state is State.BUSY:
                msg = f"{session.name or session.ref} is mid-turn; a heal waits for the turn to end"
                raise CcError(msg)
            # `/remote-control` starts no turn and queues nothing, so the message confirmation
            # proves nothing either way: the heartbeat below is the evidence that counts.
            with contextlib.suppress(NotConfirmedError):
                send_message_held(
                    ctx, session, SendRequest(text="/remote-control", force=True), pacing
                )
        else:
            step = "respawn"
            check_session_account(ctx, session)
            ctx.claude_for(session.account).respawn(session.id)
    evidence = _fresh_heartbeat(ctx, session, now, wait, pacing)
    if evidence is None:
        msg = f"{step} done, but no heartbeat followed within {wait:g}s: cannot verify"
        raise NotConfirmedError(msg)
    return HealResult(session, step, healed=True, evidence=evidence)


def check_session_account(ctx: Context, session: Session, cwd: Path | None = None) -> None:
    """The launch gate for a (re)start of `session` on its own account; nothing without accounts.

    A respawn starts a new claude process, so it bills whatever login the account has NOW: it
    gets the same identity check as a new session.
    """
    account = ctx.account(session.account)
    if account is None:
        return
    where = cwd or Path(session.cwd)
    accounts.check_launch(_gate(ctx, account), account, where if where.is_dir() else ctx.paths.home)


def restart_session(
    ctx: Context, ref: str, *, force: bool = False, fresh: bool = False, pacing: Pacing = Pacing()
) -> NewResult | Session:
    """`claude respawn <id>`, or with `fresh` a stop and a new session with the same name/options.

    A keepalive session whose saved flags differ from its entry gets the entry's, in the same
    conversation (`_apply_entry`): a respawn alone would reuse the old ones for ever.

    Refused while busy or attached unless `force`. On tmux a restart is a stop and a start of
    the same conversation in a new pane (issue #13 §4); `fresh` starts a new one there.

    A restart that is a stop and a start is refused from inside the session, also with `force`
    (`_refuse_from_inside`); a respawn is claude's own to finish.
    """
    session = resolve_session(ctx, ref, read_sessions(ctx, include_all=False))
    if not session.background:
        return _restart_pane(ctx, session, force=force, fresh=fresh, pacing=pacing)
    if not force:
        if session.state is State.BUSY:
            msg = f"{session.name or session.ref} is mid-turn; --force restarts it anyway"
            raise CcError(msg)
        clients = attached_clients(session)
        if clients:
            msg = (
                f"a terminal is attached to {session.name or session.ref} "
                f"({describe_clients(ctx, clients)}); a respawn disconnects it. --force overrides"
            )
            raise CcError(msg)
    entry = keepalive_entry(ctx, session)
    account = ctx.account(session.account)
    with keepalive.session_lock(ctx.paths, session.session_id or session.id):
        if not fresh:
            job = _jobs_of(ctx, account).jobs.get(session.id)
            if entry is not None and job is not None and _entry_applies(ctx, entry, session, job):
                _refuse_from_inside(session)
                return _apply_entry(ctx, session, entry, job, pacing)
            check_session_account(ctx, session)
            ctx.claude_for(account).respawn(session.id)
            return session
        # Stop, replace and rebind under the one lock: a supervisor tick must not resume the old
        # conversation while the replacement is starting. The replacement's account is checked
        # BEFORE the stop, so a refusal leaves the session running.
        _refuse_from_inside(session)
        request = _replacement(ctx, session, entry)
        check_replacement_account(ctx, session, request)
        if entry is not None:
            keepalive.check_writable(ctx.paths)  # before the stop: a refusal leaves it running
        stop_held(ctx, session.session_id, account, pacing)
        result = new_session_held(ctx, request, pacing)
        if entry is not None:
            result = _bound_fresh(ctx, entry, result)
    return result


def _shown_session(session: Session) -> str:
    """A bg session's short id; a tmux session's conversation id (it has no short id)."""
    return session.id or session.session_id


def _refuse_from_inside(session: Session) -> None:
    """Refuse to stop the session ccs itself runs in: that kills ccs before it starts it again."""
    if session.pid is None:
        return
    above = process_tree.read_process_table().ancestors(os.getpid())
    if any(process.pid == session.pid for process in above):
        msg = (
            f"this ccs runs inside {session.name or session.ref}: stopping the session would kill "
            f"ccs before it starts it again; run it from another terminal or session"
        )
        raise CcError(msg)


def _drift_fix(ctx: Context, session: Session, job: jobs.JobState) -> str:
    """The command that gives a drifted keepalive session its entry's flags."""
    try:
        replaceable = _flags_replaceable(ctx, session, job)
    except SourceUnreadableError as error:  # a health line: it says what it could not check
        return (
            f"cannot tell whether {_restart_command(session)} can keep the conversation ({error})"
        )
    if replaceable:
        return f"{_restart_command(session)} applies the entry and keeps the conversation"
    return f"{_restart_command(session, ' --fresh')} applies the entry in a NEW conversation"


def _restart_command(session: Session, option: str = "") -> str:
    return f"`ccs restart {shlex.quote(session.name or session.id)}{option}`"


def _flags_replaceable(ctx: Context, session: Session, job: jobs.JobState) -> bool:
    """Can the saved job be dropped and the conversation resumed with other flags?

    Not when claude would delete its worktree with it, nor with no transcript to resume from.
    """
    # The transcript is in the folder of the account the session runs on, and no other's.
    return not job.in_worktree and _has_transcript(
        ctx, session.session_id, ctx.account(session.account)
    )


def _entry_applies(ctx: Context, entry: Keepalive, session: Session, job: jobs.JobState) -> bool:
    return (
        job.respawn_flags_valid
        and bool(entry_drift(entry, job.respawn_flags))
        and _flags_replaceable(ctx, session, job)
    )


def _apply_entry(
    ctx: Context, session: Session, entry: Keepalive, job: jobs.JobState, pacing: Pacing
) -> NewResult:
    """Restart a keepalive session with its entry's flags; the caller holds the uuid's lock.

    Claude keeps a job's flags for its whole life: a resume that passes others starts a copy. So
    the job is dropped (`claude rm`) and the conversation resumed with the full set of flags. It
    keeps its uuid, and with it the short id, the pin and the Remote Control link.

    What the start needs is checked before the stop, and the new flags are recorded first:
    interrupted anywhere, the next resume (the supervisor's, or `ccs resume`) uses them.
    """
    uuid, who = session.session_id, session.name or session.ref
    account = ctx.account(session.account)
    record = _record_of(ctx, uuid, who)
    work_dir = _work_dir(record.dir if record and record.dir else session.cwd, who)
    check_session_account(ctx, session, work_dir)
    ensure_trusted(work_dir, ctx.paths_for(account), approve_now=False, auto=ctx.config.trust.auto)
    options = _entry_options(entry, launch_options(job.respawn_flags), keep_agent=True)
    found = sessions.Record(
        backend=sessions.BG,
        dir=str(work_dir),
        name=session.name,
        since=sessions.now_iso(),
        account=session.account,
    )
    sessions.update(ctx.paths, uuid, lambda r: replace(r or found, argv=options))
    try:
        stop_held(ctx, uuid, account, pacing)
        failed = _drop_job(ctx, uuid, account, job, pacing)
        try:
            done = _resume_held(ctx, session, account, detach=True, trust=False, pacing=pacing)
        except StartUnknownError:
            raise  # cannot tell is not a failure: it keeps its own wording and exit code
        except CcError as error:
            msg = (
                f"restarting {who} with its entry's flags failed: {error}; its conversation is "
                f"kept, and `ccs resume {uuid}` (or the supervisor) starts it with them"
            )
            raise CcError(msg) from error
        result = done if isinstance(done, NewResult) else _finish(ctx, done, pacing)
    except KeyboardInterrupt as error:
        msg = (
            f"interrupted while restarting {who}; its conversation is kept. If it is stopped, "
            f"`ccs resume {uuid}` (or the supervisor) starts it. If `ccs doctor` then still says "
            f"its flags differ, run {_restart_command(session)} again"
        )
        raise CcError(msg) from error
    # What counts is what the resume found: with the job still there it was a bare one, which runs
    # it again as it was. `claude rm` can fail and have dropped the job all the same.
    if failed and (isinstance(done, NewResult) or done.launch.pending is None):
        msg = (
            f"{who} runs again, but with its old flags: {failed}. "
            f"It is running as {_shown_session(result.session)}: do not start it again. The "
            f"entry's flags were not applied; {_restart_command(session)} tries again once "
            f"that is cleared"
        )
        raise CcError(msg)
    return _bound(ctx, entry, result)


def _bound(ctx: Context, entry: Keepalive, result: NewResult) -> NewResult:
    """After a restart of the same conversation: a binding that cannot be saved is a note.

    The binding still names the conversation, which the supervisor finds by it: nothing is lost.
    """
    try:
        keepalive.bind(ctx.paths, entry.key, result.session)
    except (CcError, OSError) as error:
        who = result.session.name or result.session.ref
        note = (
            f"{who} runs again as {_shown_session(result.session)}, but cc could not save its new "
            f"job id in keepalive entry {entry.key!r} ({error}). The binding still names its "
            f"conversation, so the supervisor still finds it; do not restart it again"
        )
        return replace(result, notes=(*result.notes, note))
    return result


def _bound_fresh(ctx: Context, entry: Keepalive, result: NewResult) -> NewResult:
    """After a fresh restart: a binding that cannot be saved is a note, with its risk."""
    try:
        keepalive.bind(ctx.paths, entry.key, result.session)
    except (CcError, OSError) as error:
        who = result.session.name or result.session.ref
        key = shlex.quote(entry.key)
        note = (
            f"{who} runs as {_shown_session(result.session)}, a NEW conversation, but cc could not "
            f"bind it to keepalive entry {entry.key!r} ({error}). The entry still points at the "
            f"old, stopped conversation, so `ccs supervise` may start a second session or stop "
            f"this one. Leave the entry off: `ccs keep {key} off`. The new session keeps running "
            f"unsupervised until the binding is fixed (tracked in "
            f"https://github.com/code-is-magic/agent-sessions/issues/264). Do not restart it again"
        )
        return replace(result, notes=(*result.notes, note))
    return result


def _drop_job(
    ctx: Context, uuid: str, account: Account | None, job: jobs.JobState, pacing: Pacing
) -> str:
    """`claude rm` a stopped job, then wait until claude no longer lists it; what failed, or ""."""
    try:
        ctx.claude_for(account).remove(job.job_id)
    except CcError as error:
        return f"claude did not drop its saved job ({error})"
    deadline = time.monotonic() + pacing.stop_wait
    while observe(ctx, uuid, account).job is not None:
        if time.monotonic() >= deadline:
            return f"claude still lists its saved job {job.job_id} after `claude rm`"
        pacing.sleep(pacing.poll)
    return ""


def _restart_pane(
    ctx: Context, session: Session, *, force: bool, fresh: bool, pacing: Pacing
) -> NewResult:
    who = session.name or session.ref
    account = ctx.account(session.account)
    if session.state is State.BUSY and not force:
        msg = f"{who} is mid-turn; --force restarts it anyway"
        raise CcError(msg)
    with keepalive.session_lock(ctx.paths, session.session_id):
        seen = observe(ctx, session.session_id, account)
        seen.refuse_unsure(who)
        if seen.pane is not None and seen.pane.attached and not force:
            msg = f"a terminal is attached to {who} in tmux; a restart closes its pane. --force"
            raise CcError(msg)
        _refuse_from_inside(session)
        check_session_account(ctx, session)  # before the stop: a refusal leaves it running
        stop_held(ctx, session.session_id, account, pacing)
        if fresh:
            request = replace(_replacement(ctx, session, None), backend=sessions.TMUX)
            return new_session_held(ctx, request, pacing)
        return resume_held(
            ctx, session.session_id, detach=True, pacing=pacing, account=session.account or None
        )


def _replacement(ctx: Context, session: Session, entry: Keepalive | None) -> NewRequest:
    """What `restart --fresh` starts: the same name, folder, account and launch options.

    A keepalive entry's own permission and agent win. Otherwise the options are the record's
    (issue #13 §1), else the ones the job saved, minus identity and lifecycle flags.
    """
    # The replacement stays where the session was: bg here (a tmux restart says tmux itself), and
    # a keepalive entry's always (issue #13 §6), whatever `[new] backend` says.
    keep = NewRequest(
        name=session.name,
        detach=True,
        account=session.account or None,
        backend=sessions.BG,
    )
    record = _records_or_none(ctx.paths).get(session.session_id)
    options: tuple[str, ...] | None = None
    if record is not None and record.argv:
        options = record.argv
    else:
        job = _jobs_of(ctx, ctx.account(session.account)).jobs.get(session.id)
        options = launch_options(job.respawn_flags) if job is not None else None
    directory = record.dir if record is not None and record.dir else session.cwd
    if entry is None:
        return replace(keep, dir=directory, options=options)
    if options is None:  # nothing saved: the entry and the config decide, as for a new session
        return replace(keep, dir=entry.dir, permission=entry.permission, agent=entry.agent or None)
    return replace(keep, dir=entry.dir, options=_entry_options(entry, options))


# What a keepalive entry sets itself: dropped from a session's saved options before it is added.
_PERMISSION_FLAGS = frozenset({"--permission-mode", "--dangerously-skip-permissions"})
_AGENT_FLAGS = frozenset({"--agent"})
_BARE_FLAGS = frozenset({"--dangerously-skip-permissions"})  # the others take a value


def _entry_options(
    entry: Keepalive, options: tuple[str, ...], *, keep_agent: bool = False
) -> tuple[str, ...]:
    """`options` with the entry's own permission and agent in place of theirs.

    `keep_agent`: an entry that names no agent leaves the session's alone.
    """
    agent = ("--agent", entry.agent) if entry.agent else ()
    names = _PERMISSION_FLAGS if keep_agent and not agent else _PERMISSION_FLAGS | _AGENT_FLAGS
    _, rest = _split_flags(options, names)
    return (*rest, *permission_args(entry.permission), *agent)


def _split_flags(
    words: tuple[str, ...], names: frozenset[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the `names` flags with their values, every other word); `--flag=value` becomes two words."""
    taken: list[str] = []
    rest: list[str] = []
    value_next = False
    for word in words:
        name, equals, value = word.partition("=")
        if value_next:
            taken.append(word)
            value_next = False
        elif name in names:
            taken.extend((name, value) if equals else (name,))
            value_next = not equals and name not in _BARE_FLAGS
        else:
            rest.append(word)
    return tuple(taken), tuple(rest)


def entry_drift(entry: Keepalive, flags: tuple[str, ...]) -> str:
    """How a session's saved flags differ from its keepalive entry; "" when they agree.

    An entry that names no agent says nothing about the session's.
    """
    lacks: list[str] = []
    differs: list[str] = []
    if not any(flag.split("=", 1)[0] == "--remote-control" for flag in flags):
        lacks.append("--remote-control")
    pairs = [(_PERMISSION_FLAGS, permission_args(entry.permission))]
    if entry.agent:
        pairs.append((_AGENT_FLAGS, ("--agent", entry.agent)))
    for names, wanted in pairs:
        saved, _ = _split_flags(flags, names)
        if _plain_permission(saved) == _plain_permission(wanted):
            continue
        if not saved:
            lacks.extend(wanted)
        else:
            differs.append(f"{' '.join(saved)} (its entry: {' '.join(wanted) or 'none'})")
    parts = [f"saved flags lack {' '.join(lacks)}"] if lacks else []
    if differs:
        parts.append(f"saved flags have {', '.join(differs)}")
    return ", ".join(parts)


def _plain_permission(words: tuple[str, ...]) -> tuple[str, ...]:
    """Claude's two spellings of one mode, as one."""
    bypass = ("--permission-mode", "bypassPermissions")
    return bypass if words == ("--dangerously-skip-permissions",) else words


# --- move (issue #13 §4) --------------------------------------------------------------------------


def move_session(
    ctx: Context, ref: str, to: str, *, force: bool = False, pacing: Pacing = Pacing()
) -> NewResult:
    """Run a conversation on the other backend: `stop` on one, then `start` on the other.

    The uuid, name, folder, launch options and account stay; Remote Control comes back. Under the
    conversation's lock: refused unless cc manages it and it is not a keepalive session; mid-turn
    or with a terminal attached only with `force`. Everything the start needs (the account's
    identity check, the folder's trust, tmux answering) is checked BEFORE the stop, so a refusal
    leaves it running where it was. `backend` is recorded first: interrupted after that, the
    session is either still where it was, stopped (`ccs resume` starts it on `to`), or moved.
    A stopped session is only re-pointed and started. A running one is refused, also with `force`,
    from inside itself (`_refuse_from_inside`): the move would kill ccs before it starts it again.
    """
    if to not in sessions.BACKENDS:
        msg = f"--to must be one of {', '.join(sessions.BACKENDS)}, not {to!r}"
        raise CcError(msg)
    reg = ctx.read(include_all=True, with_transcripts=True, with_subagents=False)
    target = resolve_resumable(ref, reg, ctx.only)
    owner = session_account(ctx, target, None)
    uuid = target.session_id
    who = target.name or target.ref
    with keepalive.session_lock(ctx.paths, uuid):
        record = _record_of(ctx, uuid, who)
        if record is None:
            msg = f"{who} is not a session cc manages; `ccs adopt` it first"
            raise CcError(msg)
        if any(b.session_id == uuid for b in keepalive.read_bindings(ctx.paths).values()):
            msg = f"{who} is a keepalive session: it always runs on bg"
            raise CcError(msg)
        seen = observe(ctx, uuid, owner)
        seen.refuse_unsure(who)
        if seen.where is Where.EXTERNAL:
            msg = f"{who} runs outside cc; stop it where it runs, then `ccs move` it"
            raise CcError(msg)
        if seen.where.value == to:
            return _already_running(ctx, target, seen, owner, detach=True)
        if seen.live is not None:  # before the record changes or anything stops, even with force
            _refuse_from_inside(seen.live)
        if seen.running and not force:
            _refuse_busy_or_attached(seen, who)
        _preflight_move(ctx, record, owner, to, who)
        previous = record.backend
        sessions.update(ctx.paths, uuid, lambda r: None if r is None else replace(r, backend=to))
        if seen.running:
            try:
                stop_held(ctx, uuid, owner, pacing)
            except CcError:
                sessions.update(
                    ctx.paths, uuid, lambda r: None if r is None else replace(r, backend=previous)
                )
                raise
        done = _resume_held(ctx, target, owner, detach=True, trust=False, pacing=pacing)
    return done if isinstance(done, NewResult) else _finish(ctx, done, pacing)


def _refuse_busy_or_attached(seen: Observed, who: str) -> None:
    live = seen.live
    if live is not None and live.state is State.BUSY:
        msg = f"{who} is mid-turn; wait, or --force moves it anyway"
        raise CcError(msg)
    attached = (
        seen.pane.attached if seen.pane is not None and seen.where is Where.TMUX
        else len(attached_clients(live)) if live is not None else 0
    )  # fmt: skip
    if attached:
        msg = f"a terminal is attached to {who}; a move closes it. --force moves it anyway"
        raise CcError(msg)


def _preflight_move(
    ctx: Context, record: sessions.Record, owner: Account | None, to: str, who: str
) -> None:
    """What the start on `to` needs, checked before anything stops (issue #13 §4 move step 3)."""
    work_dir = _work_dir(record.dir, who)
    if owner is not None:
        accounts.check_launch(_gate(ctx, owner), owner, work_dir)
    ensure_trusted(work_dir, ctx.paths_for(owner), approve_now=False, auto=ctx.config.trust.auto)
    if to == sessions.TMUX:
        if shutil.which("tmux") is None:
            msg = f"cannot move {who} to tmux: no tmux on PATH"
            raise CcError(msg)
        agents_server(ctx).panes()  # it answers (or does not run yet)


@dataclass(frozen=True)
class SavedOptions:
    """The launch options claude saved for a background session (`respawnFlags`)."""

    permission: str | None = None
    model: str | None = None
    agent: str | None = None
    effort: str | None = None
    settings_override: bool = False


def saved_options(ctx: Context, session: Session) -> SavedOptions:
    """What `restart --fresh` carries over, from `~/.claude/jobs/<id>/state.json` (read-only).

    The replacement is the same session minus the conversation; with no saved record the config
    decides, as for a new session.
    """
    if not session.background:
        record = sessions.read(ctx.paths).get(session.session_id)
        if record is None:
            return SavedOptions()
        flags = list(record.argv)
    else:
        job = _jobs_of(ctx, ctx.account(session.account)).jobs.get(session.id)
        if job is None or not job.respawn_flags_valid:
            return SavedOptions()
        flags = list(job.respawn_flags)
    values: dict[str, str | None] = {"permission": ""}
    for key, flag in (
        ("permission", "--permission-mode"),
        ("model", "--model"),
        ("agent", "--agent"),
        ("effort", "--effort"),
    ):
        for index, arg in enumerate(flags):
            if arg == flag:
                value = flags[index + 1] if index + 1 < len(flags) else ""
                values[key] = value if value and not value.startswith("--") else None
            elif arg.startswith(flag + "="):
                values[key] = arg[len(flag) + 1 :] or None
    if "--dangerously-skip-permissions" in flags:
        values["permission"] = "danger"
    return SavedOptions(
        **values,
        settings_override=any(
            arg == flag or arg.startswith(flag + "=")
            for arg in flags
            for flag in accounts.SETTINGS_FLAGS
        )
        and not approvals.own_settings(ctx, session.session_id, flags),
    )


@dataclass(frozen=True)
class KeepStatus:
    key: str
    name: str
    supervised: bool
    bound_to: str


def keep(ctx: Context, ref: str, *, on: bool | None = None) -> KeepStatus:
    """Show or change whether `ccs supervise` keeps an entry alive (its pause flag)."""
    entry = keepalive.find_entry(ctx.config.keepalive, ref)
    if entry is None:
        keys = ", ".join(e.key for e in ctx.config.keepalive) or "none configured"
        msg = f"no keepalive entry {ref!r} (keys: {keys})"
        raise CcError(msg)
    account = keepalive_account(ctx, entry)
    if ctx.only and account is not None and account.name != ctx.only:
        raise elsewhere_error(ref, [account.name], ctx.only)
    if on is not None:
        keepalive.set_paused(ctx.paths, entry.key, paused=not on)
    binding = keepalive.read_bindings(ctx.paths).get(entry.key)
    return KeepStatus(
        key=entry.key,
        name=entry.name,
        supervised=not keepalive.is_paused(ctx.paths, entry.key),
        bound_to=binding.id if binding else "",
    )


# --- mcp install ----------------------------------------------------------------------------------

MCP_SERVER_NAME = "cc"


def ccs_executable() -> Path:
    """The `ccs` on PATH, absolute and unresolved (`~/.local/bin/ccs`), for a registration.

    Absolute, because Claude Code starts MCP servers with its own environment (a launchd-started
    session may not have `~/.local/bin` on PATH); unresolved, because uv repoints that symlink on
    a reinstall while the tool venv's own path can move (issue #44). Only when it is this very
    program: a `ccs` PATH finds that is another file (an earlier PATH entry) is refused rather than
    registered. Under `python -m` the running file is unknown, and PATH's is taken as found
    (absolute entries only, `aliases.path_ccs`).
    """
    found = aliases.path_ccs()
    if found is None:
        msg = "cannot find `ccs` on PATH to register; install the package (uv tool install) first"
        raise CcError(msg)
    running = aliases.running_executable()
    if running is not None and not aliases.same_file(found, running):
        msg = (
            f"the `ccs` on PATH ({found}) is not the ccs running ({running}); refusing to "
            "register it: fix PATH so it finds this ccs, or run `ccs mcp install` as the PATH ccs"
        )
        raise CcError(msg)
    return found


def registered_command(global_config: Path) -> list[str] | None:
    """The user-scope `cc` server's command and args in a global config file; `None` if absent."""
    try:
        data = json.loads(global_config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        msg = f"cannot read {global_config} for the current `cc` registration: {error}"
        raise CcError(msg) from error
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get(MCP_SERVER_NAME) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return None
    command = entry.get("command")
    args = entry.get("args")
    words = [command] if isinstance(command, str) else []
    words.extend(a for a in (args if isinstance(args, list) else []) if isinstance(a, str))
    return words


def _install_one(claude: Claude, global_config: Path, command: list[str], account: str) -> str:
    """Make one account's `cc` registration run `command`: unchanged, updated or added.

    `account` names it in the error when the old registration was removed and the new one could
    not be added, which leaves the account with no `cc` at all.
    """
    current = registered_command(global_config)
    wanted = shlex.join(command)
    if current == command:
        return f"unchanged: cc runs {wanted}"
    if current is not None:
        claude.mcp_remove(MCP_SERVER_NAME)
        try:
            claude.mcp_add(MCP_SERVER_NAME, command)
        except CcError as error:
            msg = (
                f"cc is now unregistered on {account}: removed the old `cc` "
                f"({shlex.join(current)}), then adding {wanted} failed: {error}; "
                "re-run `ccs mcp install`"
            )
            raise CcError(msg) from error
        return f"updated: cc runs {wanted} (was {shlex.join(current)})"
    claude.mcp_add(MCP_SERVER_NAME, command)
    return f"added: cc runs {wanted}"


def mcp_install(
    ctx: Context, executable: Path | None = None, *, account: str = "", all_accounts: bool = False
) -> list[str]:
    """Register `cc` as `<PATH ccs> mcp` in user scope (spec §4.2); one line per account.

    Idempotent: each account's registration is read from its global config file and left alone
    when it already runs that command; any other command is removed (`claude mcp remove cc -s
    user`) and added again; a missing one is added. In multi-account mode it is done for `account`
    (default: the home account) or for every account with `all_accounts`, through each account's
    own `claude` (`Context.claude_for`).
    """
    exe = executable or ccs_executable()
    command = [str(exe), "mcp"]
    if not ctx.multi:
        if account or all_accounts:
            msg = "--account/--all need [accounts] in ~/.config/cc/config.toml"
            raise CcError(msg)
        return [_install_one(ctx.claude, ctx.paths.claude_json, command, "this account")]
    table = accounts.table(ctx.config)
    targets = (
        list(table.accounts)
        if all_accounts
        else [accounts.get(ctx.config, account or table.home.name)]
    )
    lines: list[str] = []
    for target in targets:
        claude, config = ctx.claude_for(target), ctx.paths_for(target).claude_json
        try:
            lines.append(f"{target.name}: " + _install_one(claude, config, command, target.name))
        except CcError as error:
            # Accounts already changed must still be reported, with what failed after them.
            done = "".join(f"\n  {line}" for line in lines) or " none"
            msg = f"stopped at {target.name}: {error}\naccounts done before it:{done}"
            raise CcError(msg) from error
    return lines


def _crew_named(
    session: str, records: dict[str, sessions.Record], rows: dict[str, Row]
) -> list[str]:
    """The uuids `session` can mean: a uuid, else a short id, else a name."""
    matches = [key for key in records if session == key]
    if not matches:
        matches = [key for key, row in rows.items() if session == row.session.id]
    if not matches:
        matches = [
            key
            for key, record in records.items()
            if session == (rows[key].session.name if key in rows else record.name)
        ]
    return matches


def _crew_tree_match(
    session: str, records: dict[str, sessions.Record], rows: dict[str, Row]
) -> list[str]:
    matches = _crew_named(session, records, rows)
    if len(matches) != 1:
        msg = f"{session!r} does not identify one managed session; use its uuid"
        raise CcError(msg)
    return matches


def crew_tree(ctx: Context, session: str | None = None) -> list[dict[str, object]]:
    """Managed teams as nested session objects, including stopped conversations.

    With `ctx.only`, just that account's sessions, and only they can be the one named.
    """
    every = {key: record for key, record in sessions.read(ctx.paths).items() if not record.conflict}
    home = _home_name(ctx)
    records = {
        key: record
        for key, record in every.items()
        if not ctx.only or record.owner(home) == ctx.only
    }
    listing = list_sessions(ctx, include_all=True, every_age=True)
    all_rows = {
        row.session.session_id: row
        for row in listing.rows
        if row.managed and row.session.session_id in every
    }
    rows = {key: row for key, row in all_rows.items() if key in records}
    if session:
        here = _crew_named(session, records, rows)
        elsewhere = _crew_named(session, every, all_rows)
        if ctx.only and elsewhere and not here:
            owners = {every[key].owner(home) for key in elsewhere}
            raise elsewhere_error(session, owners, ctx.only)
        roots = _crew_tree_match(session, records, rows)
    else:
        roots = [key for key in records if lineage.parent_of(records, key) is None]
    seen: set[str] = set()

    def node(key: str) -> dict[str, object]:
        record = records[key]
        row = rows.get(key)
        return {
            "session_id": key,
            "name": row.session.name if row else record.name,
            "state": row.state.value if row else "unknown",
            "account": row.session.account if row else record.account,
            "age": age(row.session.started_at_ms, time.time()) if row else "?",
            "independent": record.crew.independent if record.crew else False,
            "children": [],
        }

    result: list[dict[str, object]] = []
    candidates = roots if session else [*roots, *records]
    for root in candidates:
        if root in seen:
            continue
        root_node = node(root)
        result.append(root_node)
        stack = [(root, root_node)]
        seen.add(root)
        while stack:
            key, current = stack.pop()
            children: list[dict[str, object]] = []
            pending = []
            for child in lineage.children_of(records, key):
                if child not in seen:
                    seen.add(child)
                    child_node = node(child)
                    children.append(child_node)
                    pending.append((child, child_node))
            current["children"] = children
            stack.extend(reversed(pending))
    return result


def format_crew_tree(trees: list[dict[str, object]]) -> str:
    """Render nested teams as a terminal tree."""
    lines: list[str] = []

    stack = [(tree, "", "") for tree in reversed(trees)]
    while stack:
        node, prefix, branch = stack.pop()
        independent = "  independent" if node["independent"] else ""
        lines.append(
            f"{prefix}{branch}{node['name'] or '(unnamed)'}  {node['state']}  "
            f"{node['account'] or '—'}  {node['age']}{independent}"
        )
        children = node["children"]
        if isinstance(children, list):
            child_prefix = prefix + ("   " if branch == "└─ " else "│  " if branch else "")
            for index in reversed(range(len(children))):
                child = children[index]
                if isinstance(child, dict):
                    stack.append(
                        (child, child_prefix, "└─ " if index == len(children) - 1 else "├─ ")
                    )
    return "\n".join(lines)


def serialize_crew_tree(trees: list[dict[str, object]], *, indent: int | None = None) -> str:
    """Serialize a tree, refusing clearly when JSON nesting exceeds Python's limit."""
    try:
        return json.dumps(trees, indent=indent)
    except RecursionError as error:
        msg = "crew tree is too deep to serialize; select a smaller subtree"
        raise CcError(msg) from error
