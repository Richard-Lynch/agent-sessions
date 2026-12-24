"""The sessions cc manages: one record per conversation uuid in `~/.local/state/cc/sessions.json`.

A record holds what cannot be re-derived (issue #13 §1): which backend `resume` starts the session
on, the directory it runs in, its display name, its launch options and, with `[accounts]`, the
account it belongs to for its whole life. Whether and where a session runs is read from Claude's
listing, `ps` and tmux each time (§2). A verified stop records the particular job id so a
pidless job can be distinguished from an unexpected exit; a new launch clears that evidence.

The file replaced `started.json`, an append-only list with one entry per start. On the first read
without a `sessions.json` the old file is folded into one record per uuid; it is then only read,
never written.

Every read-modify-write holds `sessions.lock` (innermost of cc's locks: it is never held while
waiting for anything else) and publishes by temp file + rename, so a reader never sees half a
file. An unreadable file is an error, never "no sessions".
"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agent_sessions import keepalive
from agent_sessions.config import Paths
from agent_sessions.errors import SourceUnreadableError

BG = "bg"
TMUX = "tmux"
BACKENDS = (BG, TMUX)


@dataclass(frozen=True)
class Crew:
    parent: str | None
    origin: Literal["session", "cli"]
    depth: int
    independent: bool
    spawned_at: str
    task: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "task", self.task[:200])


@dataclass(frozen=True)
class Record:
    """One managed conversation. `account` and `chosen_by` only with `[accounts]`."""

    backend: str
    dir: str
    name: str
    argv: tuple[str, ...] = ()
    since: str = ""
    account: str = ""
    chosen_by: str = ""
    # Migration found `started.json` entries for this uuid naming different accounts (only a
    # transcript copied by hand does that): every lifecycle command refuses it.
    conflict: tuple[str, ...] = field(default=())
    crew: Crew | None = None
    stopped_job: str = ""  # verified explicit stop of this particular background job
    # When cc launched it, if it still had no process when cc stopped waiting for it.
    starting_since: str = ""
    # Set with `starting_since` when claude printed a job id that cc never saw listed: a retry
    # inside the grace is "cannot tell", not "starting" (https://github.com/Richard-Lynch/agent-sessions/issues/204).
    unconfirmed: str = ""
    # The conversation its process went on to (`/clear`, `/resume`): that one is the session now,
    # this one is history. Cleared when this one is started again. Only `move` writes it, and only
    # between conversations of one session.
    continued: str = ""
    # When a start the person was to attach to wrote this record; removed when they attach, or the
    # start was detached. A record that still has it, with nobody attached, was killed outright
    # (`ccs doctor`). Records written before it existed never have it.
    unattached: str = ""

    def as_json(self) -> dict[str, object]:
        data: dict[str, object] = {
            "backend": self.backend,
            "dir": self.dir,
            "name": self.name,
            "argv": list(self.argv),
            "since": self.since,
        }
        if self.account:
            data["account"] = self.account
            data["chosen_by"] = self.chosen_by
        if self.conflict:
            data["conflict"] = list(self.conflict)
        if self.crew is not None:
            data["crew"] = asdict(self.crew)
        if self.stopped_job:
            data["stopped_job"] = self.stopped_job
        if self.starting_since:
            data["starting_since"] = self.starting_since
        if self.unconfirmed:
            data["unconfirmed"] = self.unconfirmed
        if self.continued:
            data["continued"] = self.continued
        if self.unattached:
            data["unattached"] = self.unattached
        return data

    def owner(self, home_account: str) -> str:
        """The account it lives on (no field: written without `[accounts]`, the home account)."""
        return self.account or home_account


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _strings(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return tuple(value)


def _problem(raw: object) -> str:
    """Why `raw` is not a record, or ""."""
    if not isinstance(raw, dict):
        return "not an object"
    for key in (
        "backend",
        "dir",
        "name",
        "since",
        "account",
        "chosen_by",
        "stopped_job",
        "starting_since",
        "unconfirmed",
        "continued",
        "unattached",
    ):
        if not isinstance(raw.get(key, ""), str):
            return f"{key} is not a string"
    if raw.get("backend") not in BACKENDS:
        return f"backend {raw.get('backend')!r} is not one of {', '.join(BACKENDS)}"
    if _strings(raw.get("argv", [])) is None or _strings(raw.get("conflict", [])) is None:
        return "argv and conflict must be lists of strings"
    crew = raw.get("crew")
    if crew is not None and (
        not isinstance(crew, dict)
        or "parent" not in crew
        or not (crew.get("parent") is None or isinstance(crew.get("parent"), str))
        or crew.get("origin") not in ("session", "cli")
        or type(crew.get("depth")) is not int
        or not isinstance(crew.get("independent"), bool)
        or not isinstance(crew.get("spawned_at"), str)
        or not isinstance(crew.get("task"), str)
    ):
        return "invalid crew"
    return ""


def _record(uuid: str, raw: object, path: Path) -> Record:
    problem = _problem(raw)
    if problem or not isinstance(raw, dict):
        msg = f"cannot read: {path}: record {uuid}: {problem}"
        raise SourceUnreadableError(msg)
    crew_raw = raw.get("crew")
    crew = None
    if isinstance(crew_raw, dict):
        origin = "session" if crew_raw["origin"] == "session" else "cli"
        parent = crew_raw["parent"]
        crew = Crew(
            parent=parent if isinstance(parent, str) else None,
            origin=origin,
            depth=int(crew_raw["depth"]),
            independent=bool(crew_raw["independent"]),
            spawned_at=str(crew_raw["spawned_at"]),
            task=str(crew_raw["task"]),
        )
    return Record(
        backend=str(raw["backend"]),
        dir=str(raw.get("dir", "")),
        name=str(raw.get("name", "")),
        argv=_strings(raw.get("argv", [])) or (),
        since=str(raw.get("since", "")),
        account=str(raw.get("account", "")),
        chosen_by=str(raw.get("chosen_by", "")),
        conflict=_strings(raw.get("conflict", [])) or (),
        crew=crew,
        stopped_job=str(raw.get("stopped_job", "")),
        starting_since=str(raw.get("starting_since", "")),
        unconfirmed=str(raw.get("unconfirmed", "")),
        continued=str(raw.get("continued", "")),
        unattached=str(raw.get("unattached", "")),
    )


def _parse(text: str, path: Path) -> dict[str, Record]:
    try:
        data = json.loads(text)
    except ValueError as error:
        msg = f"cannot read: {path} is not JSON ({error})"
        raise SourceUnreadableError(msg) from error
    if not isinstance(data, dict):
        msg = f"cannot read: {path} is not an object"
        raise SourceUnreadableError(msg)
    return {str(uuid): _record(str(uuid), raw, path) for uuid, raw in data.items()}


def _write(path: Path, records: dict[str, Record]) -> None:
    payload = {uuid: record.as_json() for uuid, record in sorted(records.items())}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def migrate(entries: list[object]) -> dict[str, Record]:
    """`started.json`'s entries as one record per conversation uuid (issue #13 §1).

    Each becomes a `bg` record with no launch options (a bg job keeps its own), `since` from the
    earliest entry, and the account its entries name. Entries naming two different accounts make
    a `conflict` record. An entry with no account was written before `[accounts]` existed, so it
    names the home account; it conflicts with none.
    """
    grouped: dict[str, list[dict[str, object]]] = {}
    for entry in entries:
        if isinstance(entry, dict):
            uuid = entry.get("session_id")
            if isinstance(uuid, str) and uuid:
                grouped.setdefault(uuid, []).append(entry)
    records: dict[str, Record] = {}
    for uuid, group in grouped.items():
        ordered = sorted(group, key=lambda e: str(e.get("started", "")))
        first, last = ordered[0], ordered[-1]
        named = sorted({str(e["account"]) for e in ordered if e.get("account")})
        records[uuid] = Record(
            backend=BG,
            dir=str(last.get("cwd", "")),
            name=str(last.get("name", "")),
            since=str(first.get("started", "")),
            account=named[0] if len(named) == 1 else "",
            chosen_by=str(first.get("chosen_by", "")) if named else "",
            conflict=tuple(named) if len(named) > 1 else (),
        )
    return records


def _read_unlocked(paths: Paths) -> dict[str, Record] | None:
    """The records, or None when there is no `sessions.json` yet."""
    path = paths.sessions_file
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        msg = f"cannot read: {path}: {error}"
        raise SourceUnreadableError(msg) from error
    return _parse(text, path)


def _migrated(paths: Paths) -> dict[str, Record]:
    """Under the lock: `sessions.json`, written from `started.json` first when it is missing."""
    found = _read_unlocked(paths)
    if found is not None:
        return found
    try:
        loaded: object = json.loads(paths.started_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        msg = f"cannot read: {paths.started_file} (migrating to sessions.json): {error}"
        raise SourceUnreadableError(msg) from error
    if not isinstance(loaded, list):  # never migrated as "nothing": ownership would be lost
        msg = (
            f"cannot read: {paths.started_file} is not a list (migrating to sessions.json); "
            f"move it aside to start with no managed sessions"
        )
        raise SourceUnreadableError(msg)
    records = migrate(loaded)
    _write(paths.sessions_file, records)
    return records


def migration_pending(paths: Paths) -> bool:
    """Would `read` migrate the legacy record file (a write)? Never writes itself."""
    return _read_unlocked(paths) is None and paths.started_file.exists()


def read(paths: Paths) -> dict[str, Record]:
    """Every record by uuid. Raises SourceUnreadableError for a file cc cannot use."""
    found = _read_unlocked(paths)
    if found is not None:
        return found
    if not paths.started_file.exists():
        return {}
    with keepalive.sessions_lock(paths):
        return _migrated(paths)


def get(paths: Paths, uuid: str) -> Record | None:
    return read(paths).get(uuid) if uuid else None


def update(
    paths: Paths,
    uuid: str,
    change: Callable[[Record | None], Record | None],
    *,
    wait: float = keepalive.LOCK_WAIT,
) -> Record | None:
    """Replace `uuid`'s record with `change(current)` (None removes it); returns the new one.

    The caller holds the uuid's lifecycle lock (issue #13 §4): this only serialises the file.
    """
    with keepalive.sessions_lock(paths, wait=wait):
        records = _migrated(paths)
        new = change(records.get(uuid))
        if new is None:
            records.pop(uuid, None)
        else:
            records[uuid] = new
        _write(paths.sessions_file, records)
    return new


def commit(
    paths: Paths, uuid: str, seen: Record, *, keep_argv: bool = False, preserve_stop: bool = False
) -> Record:
    """Write what a start learned: `seen`'s backend, dir, name and (unless `keep_argv`) argv.

    `account`, `chosen_by` and `since` are taken from `seen` on creation only: a session never
    changes account (issue #13 §6A). `keep_argv` keeps the record's launch options (a bare bg
    resume passes none). Crew is added when first learned and an existing block is retained.
    """

    def change(current: Record | None) -> Record:
        if current is None:
            return replace(seen, since=seen.since or now_iso(), conflict=())
        return replace(
            current,
            backend=seen.backend,
            dir=seen.dir or current.dir,
            name=seen.name or current.name,
            argv=current.argv if keep_argv else seen.argv,
            crew=current.crew if current.crew is not None else seen.crew,
            stopped_job=current.stopped_job if preserve_stop else "",
            starting_since=seen.starting_since,
            unconfirmed=seen.unconfirmed,
            continued="",
            unattached=seen.unattached,
        )

    written = update(paths, uuid, change)
    if written is None:  # pragma: no cover - change never returns None
        msg = f"cannot record session {uuid}"
        raise SourceUnreadableError(msg)
    return written


def _went_on_to(records: dict[str, Record], start: str, end: str) -> bool:
    """Is `end` reached from `start` by `continued`: one session, at two times?"""
    seen: set[str] = set()
    at = start
    while at in records and at not in seen:
        seen.add(at)
        at = records[at].continued
        if at == end:
            return True
    return False


def is_same_session(records: dict[str, Record], old: str, new: str) -> bool:
    """May the process that ran `old` take its record along to `new`?

    Yes to a conversation cc does not know, and to an earlier one of this same session. No to one
    with a record of its own: it is another session's, whose options and crew place (who may
    approve what) must not change hands because somebody opened its conversation.
    """
    return new not in records or records[old].continued == new or _went_on_to(records, new, old)


def move(paths: Paths, old: str, new: str, name: str) -> None:
    """The process that ran `old` runs `new` now: `new` gets its record, options and crew place.

    `old` keeps a record, so it can still be resumed with its options; `continued` says where its
    process went. A child's `parent` follows too. Nothing moves unless `is_same_session`.
    """
    with keepalive.sessions_lock(paths):
        records = _migrated(paths)
        was = records.get(old)
        if was is None or old == new or not is_same_session(records, old, new):
            return
        known = records.get(new)
        if known is not None and was.continued == new:
            return  # done by an earlier read; only its tmux session still had to be renamed
        ended = replace(
            was, stopped_job="", starting_since="", unconfirmed="", continued="", unattached=""
        )
        since = known.since if known is not None else now_iso()
        records[new] = replace(ended, name=name or was.name, since=since)
        records[old] = replace(ended, crew=None, continued=new)
        for uuid, record in records.items():
            if record.crew is not None and record.crew.parent == old:
                records[uuid] = replace(record, crew=replace(record.crew, parent=new))
        _write(paths.sessions_file, records)


def managed(records: dict[str, Record], uuid: str, account: str, home_account: str = "") -> bool:
    """Is the conversation cc's, on the account it is seen on (issue #13 §1 "Managed")?

    With `[accounts]` (`home_account` given) the record must name the account the session is seen
    on, so a conversation someone copied to another account does not count.
    """
    record = records.get(uuid) if uuid else None
    if record is None or record.conflict:  # a conflict is nobody's: every lifecycle refuses it
        return False
    return not home_account or record.owner(home_account) == account
