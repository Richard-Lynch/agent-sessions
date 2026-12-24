"""Which sessions a restart or a crash took, and bringing them back (issue 234).

The supervisor writes down what runs, at every pass, together with what it runs in: the Mac's boot,
cc's tmux server and each account's background daemon. When one of those has gone or been replaced,
the sessions that ran in it are lost, except those that had already ended on purpose. A session
that ends while its host stays up (stopped, quit, retired for being idle) is never lost.

`ccs restore` lists the lost sessions and resumes the chosen ones exactly as `ccs resume` does.
"""

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path

from agent_sessions import accounts, core, keepalive, registry, sessions
from agent_sessions.claude import process_tree
from agent_sessions.claude.state import Session, State
from agent_sessions.errors import CcError, StartUnknownError

FILE = "running.json"
KEEP_LOST = 7 * 86400.0  # seconds a lost session is offered for
GAP = 3.0  # seconds between two resumes, so they do not all load the machine at once
LOG_TAIL = 6 * 1024  # a quit is within 3.5 KB of the end; further back it was an earlier run
TELL_AFTER = 30.0  # seconds a loss must stand before the owner is told: a new daemon adopts jobs
PROBE_TIMEOUT = 5.0
# Claude's own line for a person quitting it (Ctrl+C twice, `/exit`). Anchored, so the same words
# in a conversation it logged do not count.
_QUIT_RE = re.compile(rb"^\S+Z \[\w+\] SessionEnd:prompt_input_exit ", re.MULTILINE)


@dataclass(frozen=True)
class Seen:
    """A running session, as the last look saw it."""

    uuid: str
    name: str
    cwd: str
    account: str
    backend: str
    pid: int
    state: str
    parent: str = ""  # its crew parent's conversation


@dataclass(frozen=True)
class Hosts:
    """What sessions run in; "" for one that is not there or cannot be told."""

    boot: str = ""
    tmux: str = ""
    daemons: dict[str, str] = field(default_factory=dict)  # by account


@dataclass(frozen=True)
class Lost:
    seen: Seen
    at: float  # when the loss was found
    last_seen: float
    told: bool = False  # the owner has been notified
    rebooted: bool = False  # the Mac went, so its old process cannot have outlived it


@dataclass(frozen=True)
class Book:
    """The file: what ran at the last look, in what, and what is lost and not yet back."""

    at: float = 0.0
    hosts: Hosts = Hosts()
    live: dict[str, Seen] = field(default_factory=dict)
    lost: dict[str, Lost] = field(default_factory=dict)


# --- the file -------------------------------------------------------------------------------------


def _path(ctx: core.Context) -> Path:
    return ctx.paths.state_dir / FILE


def _seen(raw: object) -> Seen | None:
    if not isinstance(raw, dict):
        return None
    texts = {
        key: value
        for key in ("uuid", "name", "cwd", "account", "backend", "state", "parent")
        if isinstance(value := raw.get(key), str)
    }
    pid = raw.get("pid")
    if not core.UUID.fullmatch(texts.get("uuid", "")) or not isinstance(pid, int):
        return None
    return Seen(
        uuid=texts["uuid"],
        name=texts.get("name", ""),
        cwd=texts.get("cwd", ""),
        account=texts.get("account", ""),
        backend=texts.get("backend", ""),
        pid=pid,
        state=texts.get("state", ""),
        parent=texts.get("parent", ""),
    )


def _number(value: object) -> float:
    try:
        return float(value) if isinstance(value, int | float) else 0.0
    except OverflowError:
        return 0.0


def _hosts(raw: object) -> Hosts:
    if not isinstance(raw, dict):
        return Hosts()
    daemons = raw.get("daemons")
    pairs = daemons.items() if isinstance(daemons, dict) else ()
    return Hosts(
        str(raw.get("boot", "")),
        str(raw.get("tmux", "")),
        {str(name): str(value) for name, value in pairs},
    )


def read(ctx: core.Context) -> Book:
    """The file; an empty book when there is none, or it is not one cc wrote."""
    try:
        data: object = json.loads(_path(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Book()
    if not isinstance(data, dict):
        return Book()
    live, lost = data.get("live"), data.get("lost")
    running = [_seen(item) for item in live] if isinstance(live, list) else []
    gone: dict[str, Lost] = {}
    for item in lost if isinstance(lost, list) else []:
        seen = _seen(item.get("seen")) if isinstance(item, dict) else None
        if seen is not None:
            gone[seen.uuid] = Lost(
                seen,
                _number(item.get("at")),
                _number(item.get("last_seen")),
                told=item.get("told") is True,
                rebooted=item.get("rebooted") is True,
            )
    return Book(
        _number(data.get("at")),
        _hosts(data.get("hosts")),
        {seen.uuid: seen for seen in running if seen is not None},
        gone,
    )


def _write(ctx: core.Context, book: Book) -> None:
    data = {
        "at": book.at,
        "hosts": asdict(book.hosts),
        "live": [asdict(seen) for seen in book.live.values()],
        "lost": [asdict(lost) for lost in book.lost.values()],
    }
    path = _path(ctx)
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=1) + "\n")
            out.flush()
            os.fsync(out.fileno())  # else a crash can keep the new name and lose what is in it
        tmp.replace(path)
    except OSError as error:
        msg = f"cannot write {path}: {error}"
        raise CcError(msg) from error


@contextlib.contextmanager
def _locked(ctx: core.Context) -> Generator[None]:
    with keepalive.recovery_lock(ctx.paths):
        yield


# --- what sessions run in -------------------------------------------------------------------------


def boot_id() -> str:
    """This boot's own id (the clock can be set, so not the boot time); "" when unknown."""
    try:
        if sys.platform == "darwin":
            argv = ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
            done = subprocess.run(
                argv, check=True, capture_output=True, text=True, timeout=PROBE_TIMEOUT
            )
            return done.stdout.strip()
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _daemon_id(folder: Path, before: str) -> str:
    """The account's background daemon: its pid and start, from the lock file it holds.

    A daemon that crashed leaves the file behind, so its process must be there too. A file that
    cannot be read (half written) says nothing: `before`.
    """
    try:
        data: object = json.loads((folder / "daemon.lock").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return before
    pid = data.get("pid") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(pid, int) or pid <= 0:
        return before
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass  # it is there
    except (OSError, OverflowError):
        return ""
    return f"{pid}@{data.get('startedAt')}"


def look_at_hosts(ctx: core.Context, before: Hosts) -> Hosts:
    """What sessions run in now. What cannot be told stays as it was `before`: never "gone"."""
    try:
        info = core.agents_server(ctx).info()
        server = f"{info.pid}@{info.started}" if info else ""
    except CcError:
        server = before.tmux
    table = ctx.config.accounts
    owners = [(a.name, a) for a in table.accounts] if table else [("", None)]
    home = ctx.paths.home
    daemons = {
        name: _daemon_id(
            accounts.claude_paths(ctx.config, account, home).projects.parent,
            before.daemons.get(name, ""),
        )
        for name, account in owners
    }
    return Hosts(boot_id() or before.boot, server, daemons)


# --- looking --------------------------------------------------------------------------------------


def _running(
    ctx: core.Context, found: Iterable[Session], records: dict[str, sessions.Record]
) -> dict[str, Seen]:
    """The live sessions a `ccs resume` would bring back where they ran, keepalive ones left out.

    A claude someone runs in a terminal of their own is theirs, not one of these.
    """
    kept = keepalive.owned_ids(ctx.config.keepalive, ctx.paths, found)
    running: dict[str, Seen] = {}
    for s in found:
        uuid = s.session_id
        if not uuid or s.pid is None or uuid in kept or s.id in kept:
            continue
        record = records.get(uuid)
        if not s.background and (record is None or record.backend != sessions.TMUX):
            continue
        parent = record.crew.parent if record and record.crew else None
        backend = sessions.BG if s.background else sessions.TMUX
        running[uuid] = Seen(
            uuid, s.name, s.cwd, s.account, backend, s.pid, s.state.value, parent or ""
        )
    return running


def _quit(ctx: core.Context, uuid: str) -> bool:
    """Whether the last thing its debug log says is that a person quit it."""
    try:
        with ctx.paths.debug_log(uuid).open("rb") as log:
            size = log.seek(0, 2)
            log.seek(max(0, size - LOG_TAIL))
            return _QUIT_RE.search(log.read()) is not None
    except OSError:
        return False


def _events_since(ctx: core.Context, since: float) -> dict[str, str]:
    """Each session's last `stop` or `resume` in cc's audit log from `since` on."""
    last: dict[str, str] = {}
    try:
        lines = (ctx.paths.state_dir / "crew" / "events.jsonl").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return last
    for line in lines.splitlines():
        try:
            event: object = json.loads(line)
            if not isinstance(event, dict) or event.get("kind") not in {"stop", "resume"}:
                continue
            at = datetime.fromisoformat(str(event.get("at"))).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        if at >= since - 1:  # the log's times are whole seconds
            last[str(event.get("session"))] = str(event.get("kind"))
    return last


def _started_since(
    ctx: core.Context, records: dict[str, sessions.Record], since: float, events: dict[str, str]
) -> dict[str, Seen]:
    """Sessions cc started after the last look, which a busy machine can leave minutes old."""
    home = accounts.table(ctx.config).home.name if ctx.multi else ""
    kept = keepalive.owned_ids(ctx.config.keepalive, ctx.paths, ())
    started: dict[str, Seen] = {}
    for uuid, record in records.items():
        try:
            new = datetime.fromisoformat(record.since).timestamp() > since
        except (ValueError, OverflowError, OSError):
            new = False
        if uuid in kept or record.conflict or record.continued in records:
            continue
        if new or events.get(uuid) == "resume":
            parent = record.crew.parent if record.crew else None
            started[uuid] = Seen(
                uuid,
                record.name,
                record.dir,
                record.owner(home),
                record.backend,
                0,
                "",
                parent or "",
            )
    return started


def _candidates(
    ctx: core.Context, book: Book, hosts: Hosts, records: dict[str, sessions.Record]
) -> dict[str, Seen]:
    """The sessions whose host has gone since the last look."""
    old = book.hosts
    rebooted = bool(old.boot) and hosts.boot != old.boot
    no_tmux = bool(old.tmux) and hosts.tmux != old.tmux
    daemons = {a for a, d in old.daemons.items() if d and hosts.daemons.get(a, d) != d}
    if not (rebooted or no_tmux or daemons):
        return {}
    extra = _started_since(ctx, records, book.at, _events_since(ctx, book.at))
    ran = {**extra, **book.live}
    if rebooted:
        return ran
    gone = {u: s for u, s in ran.items() if s.backend == sessions.BG and s.account in daemons}
    if no_tmux:
        in_tmux = {u: s for u, s in ran.items() if s.backend == sessions.TMUX}
        # The server ends with its last session, so one alone may just have been closed; what
        # started since may be in the new server.
        before = [u for u in in_tmux if u in book.live or not hosts.tmux]
        if len(before) > 1:
            gone.update(in_tmux)
    return gone


def _moved_on(uuid: str, records: dict[str, sessions.Record]) -> str:
    """The conversation the session runs since a `/clear` (`sessions.move`), else its own."""
    passed = {uuid}
    while (record := records.get(uuid)) and record.continued in records:
        if record.continued in passed:
            break
        uuid = record.continued
        passed.add(uuid)
    return uuid


def _outlived(item: Lost) -> bool:
    """Whether a session listed under its old pid really still runs, its host gone.

    A job can outlive its daemon, but claude can also list a pid that is long gone. A pane under
    its old pid is only being taken down.
    """
    job = item.seen.backend == sessions.BG and not item.rebooted
    return job and process_tree.running(item.seen.pid)


def advance(
    ctx: core.Context,
    book: Book,
    found: list[Session],
    hosts: Hosts,
    *,
    unreadable: Iterable[str] = (),
    now: float,
) -> Book:
    """The book after a look: `found` is what runs now, in `hosts`.

    An account whose listing could not be read keeps its sessions as they were.
    """
    records = sessions.read(ctx.paths)
    running = _running(ctx, found, records)
    skipped = set(unreadable)
    # Which of its jobs survived a new daemon shows only in the listing: ask again next time.
    kept = {name: book.hosts.daemons.get(name, "") for name in skipped}
    hosts = replace(hosts, daemons={**hosts.daemons, **kept})
    lost = {u: x for u, x in book.lost.items() if now - x.at < KEEP_LOST}
    candidates = _candidates(ctx, book, hosts, records)
    if candidates:
        events = _events_since(ctx, book.at)
        rebooted = book.hosts.boot != hosts.boot
        for was, seen in candidates.items():
            uuid = _moved_on(was, records)
            if events.get(uuid) == "stop" or _quit(ctx, uuid):
                continue
            lost[uuid] = Lost(replace(seen, uuid=uuid), now, book.at, rebooted=rebooted)
    for uuid, item in list(lost.items()):
        again = running.get(uuid)
        if again is not None and (again.pid != item.seen.pid or _outlived(item)):
            del lost[uuid]
    left = {u: s for u, s in book.live.items() if s.account in skipped and u not in lost}
    return Book(now, hosts, {**left, **running}, lost)


def look(
    ctx: core.Context,
    found: list[Session],
    *,
    unreadable: Iterable[str] = (),
    now: float | None = None,
) -> Book:
    """Write down what runs now, and what was lost since the last look."""
    now = time.time() if now is None else now
    with _locked(ctx):
        book = read(ctx)
        after = advance(
            ctx, book, found, look_at_hosts(ctx, book.hosts), unreadable=unreadable, now=now
        )
        _write(ctx, after)
    return after


def told(ctx: core.Context, uuids: Iterable[str]) -> None:
    """The owner has been notified of these."""
    chosen = set(uuids)
    with _locked(ctx):
        book = read(ctx)
        lost = {u: replace(x, told=x.told or u in chosen) for u, x in book.lost.items()}
        _write(ctx, replace(book, lost=lost))


def forget(ctx: core.Context, uuids: Iterable[str]) -> None:
    """Stop offering these (they are back, or not wanted); nothing else about them changes."""
    chosen = set(uuids)
    with _locked(ctx):
        book = read(ctx)
        _write(ctx, replace(book, lost={u: x for u, x in book.lost.items() if u not in chosen}))


# --- showing and restoring ------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One lost session as `ccs restore` shows it."""

    seen: Seen
    lost_at: float
    last_active: str  # ISO 8601, "" when unknown
    child: bool  # a crew child: its parent decides, so it is not chosen by default

    def as_dict(self) -> dict[str, object]:
        return {
            "session_id": self.seen.uuid,
            "name": self.seen.name,
            "account": self.seen.account,
            "backend": self.seen.backend,
            "state": self.seen.state,
            "cwd": self.seen.cwd,
            "parent": self.seen.parent or None,
            "last_active_at": self.last_active or None,
            "lost_at": self.lost_at,
        }


def items(ctx: core.Context, book: Book) -> list[Item]:
    """The lost sessions, the last active first, each crew child under its parent."""
    records = sessions.read(ctx.paths)
    rows = [x for x in book.lost.values() if not ctx.only or x.seen.account == ctx.only]
    wanted = [_as_session(x.seen) for x in rows]
    default = registry.Lister("", ctx.claude, ctx.paths.projects_dir, ctx.paths.transcript_cache)
    times = registry.message_times(ctx.listers() or (default,), wanted)
    made = {
        x.seen.uuid: Item(
            replace(x.seen, name=_name(x.seen, records)),
            x.at,
            max(times.get(x.seen.uuid, ("", ""))),
            bool(x.seen.parent),
        )
        for x in rows
    }
    ranked = sorted(made.values(), key=lambda i: i.last_active, reverse=True)
    out: list[Item] = []

    def add(item: Item) -> None:
        if item in out:
            return
        out.append(item)
        for child in ranked:
            if child.seen.parent == item.seen.uuid:
                add(child)

    for item in ranked:
        if item.seen.parent not in made:
            add(item)
    for item in ranked:  # a parent loop: shown all the same
        add(item)
    return out


def _name(seen: Seen, records: dict[str, sessions.Record]) -> str:
    record = records.get(seen.uuid)
    return (record.name if record else "") or seen.name


def _as_session(seen: Seen) -> Session:
    return Session(
        kind=registry.RECORD_KIND,
        id="",
        session_id=seen.uuid,
        name=seen.name,
        cwd=seen.cwd,
        pid=None,
        status=None,
        raw_state=None,
        started_at_ms=None,
        account=seen.account,
    )


@dataclass(frozen=True)
class Result:
    """What came of one resume. `ok`: it runs (it was started, or already was)."""

    item: Item
    ok: bool
    text: str
    next_step: str = ""


def _signed_out(ctx: core.Context, account: str) -> bool:
    """Whether the account is known to be signed out; one that cannot be asked is just tried."""
    if not account or not ctx.multi:
        return False
    try:
        status = accounts.auth_status(ctx.claude_for(account), ctx.paths.home)
    except (CcError, OSError):
        return False
    return not status.logged_in


def _restore_one(ctx: core.Context, item: Item, pacing: core.Pacing) -> Result:
    uuid, account = item.seen.uuid, item.seen.account
    here = replace(ctx, only=account) if account else ctx
    try:
        result = core.resume_session(here, uuid, detach=True, pacing=pacing)
    except StartUnknownError:
        return Result(item, ok=False, text="cannot tell whether it started", next_step="ccs list")
    except CcError as error:
        return Result(item, ok=False, text=str(error), next_step=f"ccs resume {uuid}")
    return Result(item, ok=True, text=result.outcome)


def restore(
    ctx: core.Context,
    chosen: list[Item],
    report: Callable[[Result], None],
    *,
    gap: float = GAP,
    pacing: core.Pacing | None = None,
) -> list[Result]:
    """Resume each of `chosen` in turn, telling `report` as it goes; one failure stops no other.

    Nothing is ever sent to them. One that runs again is no longer lost; one that failed still is.
    """
    pacing = pacing or core.Pacing()
    results: list[Result] = []
    signed_out = {a for a in {i.seen.account for i in chosen} if _signed_out(ctx, a)}
    for item in chosen:
        account = item.seen.account
        if account in signed_out:
            login = f"ccs account login {account}"
            result = Result(item, ok=False, text=f"{account} is signed out", next_step=login)
        else:
            if any(r.ok for r in results):
                pacing.sleep(gap)
            result = _restore_one(ctx, item, pacing)
        results.append(result)
        report(result)
        if result.ok and result.text != core.STARTING:  # that one may still fail
            with contextlib.suppress(CcError):  # the next look sees it running and drops it
                forget(ctx, [item.seen.uuid])
    return results


def asking(ctx: core.Context, results: list[Result]) -> list[Item]:
    """The restored sessions that stopped at a question of Claude's, such as "Resume from summary".

    cc never answers it: which to choose is the owner's decision (issue 227).
    """
    back = {r.item.seen.uuid: r.item for r in results if r.ok}
    if not back:
        return []
    found, _ = core.read_sessions_tolerant(ctx, include_all=False)
    return [back[s.session_id] for s in found if s.session_id in back and s.state is State.WAITING]


def choose(text: str, shown: list[Item]) -> list[Item]:
    """What was typed at the prompt: numbers and ranges, `all`, `none`; empty is the default.

    Raises:
        CcError: something in it is not a number shown.
    """
    words = text.replace(",", " ").split()
    if not words:
        return [item for item in shown if not item.child]
    if words in (["none"], ["n"]):
        return []
    if words == ["all"]:
        return list(shown)
    picked: set[int] = set()
    for word in words:
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", word)
        first = int(match[1]) if match else 0
        last = int(match[2] or match[1]) if match else 0
        if not 1 <= first <= last <= len(shown):
            msg = f"{word!r} is not one of 1 to {len(shown)}"
            raise CcError(msg)
        picked.update(range(first, last + 1))
    return [item for n, item in enumerate(shown, 1) if n in picked]


def find(ctx: core.Context, book: Book, refs: list[str], shown: list[Item]) -> list[Item]:
    """The lost sessions named on the command line, by name or id.

    Raises:
        CcError: one matches nothing, several, or only another account than `--account`.
    """
    picked: list[Item] = []
    everywhere = items(replace(ctx, only=""), book) if ctx.only else shown
    for ref in refs:
        named = [i for i in everywhere if ref in {i.seen.uuid, i.seen.name, i.seen.uuid[:8]}]
        same = [i for i in named if not ctx.only or i.seen.account == ctx.only]
        if named and not same:
            raise core.elsewhere_error(ref, (i.seen.account for i in named), ctx.only)
        if len(same) != 1:
            ids = ", ".join(i.seen.uuid for i in same)
            msg = f"{ref!r} names {len(same)} lost sessions ({ids}); use the id"
            raise CcError(msg if same else f"no lost session {ref!r}; `ccs restore` lists them")
        if same[0] not in picked:
            picked.append(same[0])
    return picked


def format_items(shown: list[Item], now: float) -> str:
    """The numbered table; a crew child is marked and sits under its parent."""
    head = ("#", "NAME", "WAS", "ACCOUNT", "BACKEND", "LAST ACTIVE", "FOLDER", "ID")
    table = [
        (
            str(n),
            f"{'└ ' if i.child else ''}{i.seen.name or '(unnamed)'}",
            i.seen.state or "?",
            i.seen.account or "-",
            i.seen.backend,
            _ago(i.last_active, now),
            i.seen.cwd,
            i.seen.uuid[:8],
        )
        for n, i in enumerate(shown, 1)
    ]
    widths = [max(len(row[c]) for row in (head, *table)) for c in range(len(head))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in (head, *table)
    )


def _ago(iso: str, now: float) -> str:
    try:
        at = datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return "-"
    return f"{core.age(int(at * 1000), now)} ago"
