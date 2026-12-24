"""Scoped transcript replies, audit cursors, and asynchronous crew waits."""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import BinaryIO, Literal, NoReturn, TypedDict

from agent_sessions import core, keepalive, registry, sessions
from agent_sessions.claude.state import Session
from agent_sessions.crew import access, identity, lineage, mailbox, rooms
from agent_sessions.errors import CcError

CHUNK = 64 * 1024
MAX_READ = 8 * 1024 * 1024
MAX_REPLY = 16 * 1024
MAX_REPLIES = 20
MAX_EVENTS = 1000
MAX_TIMEOUT = 1800
PROGRESS_INTERVAL = 20.0
MAX_PER_KEY = 2  # blocking reads in flight per wait target, abandoned ones included
MAX_READS = 32  # the same, process-wide
MAX_WRITES = 16  # audit and follow writes in flight, process-wide (a wait fails if it is full)
DRAIN_WRITES = 5.0  # seconds a process exit waits for a started durable write to finish
FINAL_GRACE = 1.0  # a read that starts at the deadline (the closing poll) may take this long
_log = logging.getLogger(__name__)


class ReplyPage(TypedDict):
    replies: list[dict[str, object]]


class EventPage(TypedDict):
    events: list[dict[str, object]]
    cursor: str


def _scope(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    who: identity.Caller,
    ref: str,
    scope: Literal["wait", "replies"] = "replies",
    pending: list[dict[str, object]] | None = None,
) -> str:
    """The session `ref` names, if `who` may use it for `scope`; else a CcError.

    With `pending`, nothing is written: the audit mirrors the access check found missing are added
    to it, for the caller to write (`access.mirror`).
    """
    mailbox.validate_caller(ctx, records, who)
    target = mailbox.resolve(ctx, records, ref)
    if (
        who.uuid
        and not lineage.in_lineage(records, who.uuid, target)
        and not access.allowed(ctx, records, who, target, scope, pending)
    ):
        msg = "outside your lineage; request access to the session"
        raise CcError(msg)
    return target


def _turns(
    data: bytes,
) -> tuple[list[dict[str, object]], int | None, bool, int | None, dict[str, object] | None]:
    turns: list[dict[str, object]] = []
    text = ""
    at: object = None
    position = 0
    marker = None
    closed_marker = None
    closed_reply = None
    pending_tool = False
    for line in data.splitlines(keepends=True):
        line_start = position
        position += len(line)
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if row.get("type") == "user":
            tool_result = isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result" for block in content
            )
            if not tool_result and text:
                closed_reply = _reply(at, text)
                closed_marker = marker
                turns.append(closed_reply)
                text = ""
        elif row.get("type") == "assistant" and isinstance(content, list):
            pending_tool = any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content
            )
            if text:
                at = row.get("timestamp")
            blocks = [
                block.get("text")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ]
            if blocks:
                marker = line_start
                text += "".join(blocks)
                at = row.get("timestamp")
    if text:
        turns.append(_reply(at, text))
    return turns, marker, not pending_tool, closed_marker, closed_reply


def _reply(at: object, text: str) -> dict[str, object]:
    match = re.match(r"^STATUS: (done|partial|failed|blocked)(?:\r?\n|$)", text)
    encoded = text.encode("utf-8")
    result: dict[str, object] = {
        "at": at,
        "text": encoded[:MAX_REPLY].decode("utf-8", errors="ignore"),
        "status": match.group(1) if match else None,
    }
    if len(encoded) > MAX_REPLY:
        result["truncated"] = True
    return result


def _replies(
    ctx: core.Context, who: identity.Caller, session: str, n: int = 1
) -> tuple[ReplyPage, int | None, bool, int | None, dict[str, object] | None]:
    if not 1 <= n <= MAX_REPLIES:
        msg = "n must be between 1 and 20"
        raise CcError(msg)
    records = sessions.read(ctx.paths)
    uuid = _scope(ctx, records, who, session)
    return _read_reply(ctx, records, uuid, n)


def _read_reply(
    ctx: core.Context, records: dict[str, sessions.Record], uuid: str, n: int
) -> tuple[ReplyPage, int | None, bool, int | None, dict[str, object] | None]:
    path = identity.transcript(ctx, records[uuid], uuid)
    if path is None:
        return {"replies": []}, None, False, None, None
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            end = stream.tell()
            start = end
            data = b""
            found: list[dict[str, object]] = []
            marker = None
            complete = False
            closed_marker = None
            closed_reply = None
            while start > max(0, end - MAX_READ):
                size = min(CHUNK, start, MAX_READ - len(data))
                start -= size
                stream.seek(start)
                data = stream.read(size) + data
                usable = data if start == 0 else data.partition(b"\n")[2]
                usable_start = start + len(data) - len(usable)
                if not usable.endswith(b"\n"):
                    usable = usable.rpartition(b"\n")[0]
                found, marker, complete, closed_marker, closed_reply = _turns(usable)
                if marker is not None:
                    marker += usable_start
                if closed_marker is not None:
                    closed_marker += usable_start
                if len(found) > n:
                    break
    except OSError as error:
        msg = f"cannot read transcript: {error}; repair permissions"
        raise CcError(msg) from error
    return {"replies": found[-n:] if end else []}, marker, complete, closed_marker, closed_reply


def replies(ctx: core.Context, who: identity.Caller, session: str, n: int = 1) -> ReplyPage:
    return _replies(ctx, who, session, n)[0]


def events(
    ctx: core.Context,
    who: identity.Caller,
    since: str = "",
    kinds: list[str] | None = None,
    limit: int = 100,
) -> EventPage:
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        end = path.stat().st_size
    except FileNotFoundError:
        end = 0
    except OSError as error:
        msg = f"cannot read crew event log: {error}; repair permissions"
        raise CcError(msg) from error
    records = sessions.read(ctx.paths)
    mailbox.validate_caller(ctx, records, who)
    if since and (not since.isascii() or not since.isdecimal()):
        msg = "invalid cursor; use a cursor returned by crew_events"
        raise CcError(msg)
    if not 1 <= limit <= MAX_EVENTS:
        msg = "limit must be between 1 and 1000"
        raise CcError(msg)
    try:
        offset = int(since or "0")
    except ValueError as error:
        msg = "invalid cursor; use a cursor returned by crew_events"
        raise CcError(msg) from error
    joined = (
        {str(room["name"]) for room in rooms.list_rooms(ctx, who, joined_only=True)}
        if who.uuid
        else set()
    )
    try:
        with path.open("rb") as stream:
            return _event_page(ctx, stream, (offset, end), records, who, (kinds, limit, joined))
    except FileNotFoundError:
        if offset:
            msg = "event log is missing; restart from an empty cursor"
            raise CcError(msg) from None
        return {"events": [], "cursor": "0"}
    except OSError as error:
        msg = f"cannot read crew event log: {error}; repair permissions"
        raise CcError(msg) from error


def _event_page(
    ctx: core.Context,
    stream: BinaryIO,
    bounds: tuple[int, int],
    records: dict[str, sessions.Record],
    who: identity.Caller,
    selection: tuple[list[str] | None, int, set[str]],
) -> EventPage:
    offset, end = bounds
    kinds, limit, joined = selection
    if offset > end:
        msg = "cursor is beyond the event log; restart from an empty cursor"
        raise CcError(msg)
    if offset:
        stream.seek(offset - 1)
        if stream.read(1) != b"\n":
            msg = "cursor is not at a record boundary; use a returned cursor"
            raise CcError(msg)
    stream.seek(offset)
    selected: list[dict[str, object]] = []
    permitted = access.event_checker(ctx, records, who)
    while len(selected) < limit and stream.tell() < end:
        line = stream.readline(end - stream.tell())
        if not line or not line.endswith(b"\n"):
            break
        try:
            event = json.loads(line)
        except ValueError as error:
            msg = "crew event log is unreadable; repair it"
            raise CcError(msg) from error
        if not isinstance(event, dict):
            msg = "crew event log is unreadable; repair it"
            raise CcError(msg)
        offset = stream.tell()
        visible = (
            not who.uuid
            or (
                event.get("kind") in ("room-create", "room-join", "room-leave")
                and event.get("room") in joined
            )
            or any(
                isinstance(event.get(key), str)
                and (
                    lineage.in_lineage(records, who.uuid, str(event[key]))
                    or permitted(str(event[key]))
                )
                for key in ("session", "session_id", "from", "to", "parent", "child")
            )
        )
        if visible and (not kinds or event.get("kind", event.get("event")) in kinds):
            selected.append(event)
    return {"events": selected, "cursor": str(offset)}


@dataclass(frozen=True)
class WaitRequest:
    kind: str
    ref: str
    until: str
    mode: str
    timeout_s: int
    since: str = ""


def _timestamp(value: object) -> datetime:
    msg = "invalid timestamp; use an ISO time with a timezone"
    if not isinstance(value, str):
        raise CcError(msg)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise CcError(msg) from error
    if parsed.tzinfo is None:
        raise CcError(msg)
    return parsed.astimezone(UTC)


def _wait_audit(ctx: core.Context) -> bytes:
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        with keepalive.crew_events_lock(ctx.paths):
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                data = b""
            identity.validate_audit(data, str(path))
    except OSError as error:
        msg = f"cannot read crew event log: {error}; repair permissions"
        raise CcError(msg) from error
    return data


def _cursor_time(data: bytes, since: str) -> datetime:
    msg = "invalid cursor; use a cursor returned by crew_events"
    try:
        cursor = int(since)
    except ValueError as error:
        raise CcError(msg) from error
    if cursor > len(data) or (cursor and data[cursor - 1 : cursor] != b"\n"):
        raise CcError(msg)
    if not cursor:
        return datetime.min.replace(tzinfo=UTC)
    event = json.loads(data[:cursor].splitlines()[-1])
    return _timestamp(event.get("at"))


def _wait_times(
    ctx: core.Context, who: identity.Caller, targets: list[str], since: str
) -> dict[str, datetime]:
    if not targets and not since:
        return {}
    if since and not (since.isascii() and since.isdecimal()):
        return dict.fromkeys(targets, _timestamp(since))
    data = _wait_audit(ctx)
    if since:
        return dict.fromkeys(targets, _cursor_time(data, since))
    times: dict[str, datetime] = {}
    events = [json.loads(line) for line in data.splitlines()]
    # A send refused because the recipient is stopped never reached it, so it is not a send to
    # wait after: https://github.com/Richard-Lynch/agent-sessions/issues/112
    refused = {
        event.get("id")
        for event in events
        if event.get("record_kind") == "status"
        and event.get("status") == "failed"
        and (
            event.get("reason") == mailbox.REASON_RECIPIENT_STOPPED
            # Records written before the structured reason carry only the prose detail.
            or (event.get("reason") is None and event.get("detail") == "recipient stopped")
        )
    }
    for event in events:
        for target in targets:
            spawn = (
                event.get("kind") == "spawn"
                and event.get("ok") is True
                and event.get("parent") == who.uuid
                and event.get("child") == target
            )
            sent = (
                event.get("kind") == "mail"
                and event.get("record_kind") == "message"
                and event.get("from") == (who.uuid or "cli")
                and event.get("to") == target
                and event.get("room") is None
                and not event.get("rejection")
                and event.get("id") not in refused
            )
            if spawn or sent:
                at = _timestamp(event.get("at"))
                times[target] = max(at, times.get(target, at))
    return times


def _after(value: object, baseline: datetime) -> bool:
    return _timestamp(value) > baseline


def _wait_targets(
    ctx: core.Context,
    who: identity.Caller,
    request: WaitRequest,
    records: dict[str, sessions.Record],
    pending: list[dict[str, object]] | None = None,
) -> tuple[str, list[str]]:
    """The wait's canonical key (the session or team root's uuid, or `room:<name>`) and targets."""
    if request.kind == "room":
        rooms.require_session(ctx, who)
        data = rooms.read(ctx, request.ref)
        if data is None or not any(m["uuid"] == who.uuid for m in rooms.members(data)):
            msg = "join the room before waiting on it"
            raise CcError(msg)
        targets = [m["uuid"] for m in rooms.members(data) if m["uuid"] != who.uuid]
        if any(target not in records or records[target].conflict for target in targets):
            msg = "room member is not managed; repair membership"
            raise CcError(msg)
        return f"room:{request.ref}", targets
    root = _scope(ctx, records, who, request.ref or (who.uuid or ""), "wait", pending)
    targets = [root] if request.kind == "session" else lineage.descendants_of(records, root)
    _recheck_wait_scope(ctx, records, who, targets, pending)
    return root, targets


def _refresh_baseline(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    targets: list[str],
    baseline: dict[str, int | None],
    satisfied: set[str],
) -> list[str]:
    added = []
    for target in targets:
        if target not in baseline:
            baseline[target] = _read_reply(ctx, records, target, 1)[1]
            added.append(target)
    satisfied.intersection_update(targets)
    return added


def _recheck_wait_scope(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    who: identity.Caller,
    targets: list[str],
    pending: list[dict[str, object]] | None = None,
) -> None:
    for target in targets:
        _scope(ctx, records, who, target, "wait", pending)


class _DeadlineError(Exception):
    """The wait's deadline passed while a read was still running."""


def _expire() -> NoReturn:
    raise _DeadlineError


# Blocking reads run on daemon threads (a stuck one must not keep the process from exiting),
# bounded per key so a stuck source can only block itself: each key may have MAX_PER_KEY reads in
# flight, abandoned ones included, and MAX_READS is a global backstop. A wait's keys are the caller
# (while its ref is being resolved and authorized) and then the resolved target, never the raw ref,
# so a uuid, a name and a job alias share one allowance and a ref that names nothing, or nothing
# the caller may read, uses none. A slot is reserved before the thread starts and freed by the
# worker when it really returns.
#
# A read that can be abandoned never writes records (its context does not follow, the access check
# hands back the audit mirrors it found missing, the caller check hands back its mismatch). It only
# makes the empty events lock file and its folder, which hold no data. The wait does the writing
# itself under WRITES_KEY, before it answers, and fails if one cannot be made: an audit record is
# part of the answer. A record's line goes out in one append, so a process exit that stops a write
# leaves a missing line, never half of one; `drain_writes` gives a started write time to finish.
_lock = threading.Condition()
_in_flight: dict[str, int] = {}
CALLER_KEY = "caller"
WRITES_KEY = "writes"


# What an abandoned read that finishes after all leaves to be recorded: the write to run, if any.
type Late[T] = Callable[[Future[T]], Callable[[], None] | None]


class _BusyError(CcError):
    """Every read slot for this key (or the process) is taken: refused, retryable."""


def _reserve(key: str) -> bool:
    with _lock:
        if key == WRITES_KEY:
            if _in_flight.get(key, 0) >= MAX_WRITES:
                return False
        elif (
            _in_flight.get(key, 0) >= MAX_PER_KEY
            or sum(n for k, n in _in_flight.items() if k != WRITES_KEY) >= MAX_READS
        ):
            return False
        _in_flight[key] = _in_flight.get(key, 0) + 1
        return True


def _release(key: str) -> None:
    with _lock:
        _in_flight[key] -= 1
        if not _in_flight[key]:
            del _in_flight[key]
        _lock.notify_all()


def _hold_write() -> None:
    """Count a write that must finish even though nobody waits for it (a late audit record)."""
    with _lock:
        _in_flight[WRITES_KEY] = _in_flight.get(WRITES_KEY, 0) + 1


def drain_writes(timeout: float = DRAIN_WRITES) -> bool:
    """Wait (at most `timeout`) for the durable writes already started; whether they finished."""
    with _lock:
        return _lock.wait_for(lambda: WRITES_KEY not in _in_flight, timeout)


atexit.register(drain_writes)


def _new_thread(run: Callable[[], None]) -> threading.Thread:
    return threading.Thread(target=run, name="crew-read", daemon=True)


def _spawn[T](read: Callable[[], T], key: str) -> Future[T]:
    """Run `read` on a daemon thread; the slot is freed before the future completes."""
    pending: Future[T] = Future()

    def run() -> None:
        try:
            value = read()
        except BaseException as error:  # ruff: ignore[blind-except] handed to whoever awaits the future
            _release(key)
            pending.set_exception(error)
        else:
            _release(key)
            pending.set_result(value)

    _new_thread(run).start()
    return pending


def _log_failure[T](done: Future[T]) -> None:
    """Log what an abandoned read raised, so it is never silently dropped."""
    if not done.cancelled() and (error := done.exception()) is not None:
        _log.warning("abandoned crew_wait read failed: %s", error)


def _wake(loop: asyncio.AbstractEventLoop, woken: asyncio.Future[None]) -> Callable[..., None]:
    def set_result() -> None:
        if not woken.done():
            woken.set_result(None)

    def notify[T](_: Future[T]) -> None:
        with suppress(RuntimeError):  # the loop is gone: nobody is waiting any more
            loop.call_soon_threadsafe(set_result)

    return notify


async def _off_thread[T](
    read: Callable[[], T],
    tick: Callable[[], Awaitable[float]],
    left: Callable[[], float],
    key: str,
    late: Late[T] | None = None,
) -> T:
    """Run a blocking read in a worker while progress notices and the deadline keep their schedule.

    A thread cannot be killed, so a read that outlives the deadline (`_DeadlineError`) or the
    caller (cancellation, a failing progress notice) is abandoned: it finishes on its own, frees
    its slot, and its outcome is logged. A read that has finished always wins over the deadline,
    so an authorization failure it raised is never hidden. `late` is asked what an abandoned read
    that finishes after all has to record, and that is written on a thread an exit waits for.
    """
    if not _reserve(key):
        msg = "too many crew reads in flight for this target; retry shortly"
        raise _BusyError(msg)
    try:
        pending = _spawn(read, key)
    except BaseException:
        _release(key)
        raise
    loop = asyncio.get_running_loop()
    woken: asyncio.Future[None] = loop.create_future()
    pending.add_done_callback(_wake(loop, woken))
    grace = FINAL_GRACE if left() <= 0 else 0.0
    consumed = False
    try:
        while True:
            delay = await tick()
            if pending.done():
                consumed = True
                return pending.result()
            budget = left() + grace
            if budget <= 0:
                if pending.done():  # it finished while the deadline was being detected
                    consumed = True
                    return pending.result()
                _expire()
            await asyncio.wait({woken}, timeout=min(delay, budget))
    except BaseException:
        if not consumed:
            _abandon(pending, late)
        raise


def _abandon[T](pending: Future[T], late: Late[T] | None) -> None:
    """Log what an abandoned read raises, and let `late` record what it found when it is done."""
    pending.add_done_callback(_log_failure)  # runs now if it is done already
    if late is not None:
        pending.add_done_callback(_finish_late(late))


def _finish_late[T](late: Late[T]) -> Callable[[Future[T]], None]:
    def finish(done: Future[T]) -> None:
        todo = late(done)
        if todo is not None:
            _hold_write()
            _spawn(todo, WRITES_KEY).add_done_callback(_log_failure)

    return finish


class _Poller:
    """The blocking reads behind one `crew_wait`; each method runs in a worker thread."""

    def __init__(self, ctx: core.Context, who: identity.Caller, request: WaitRequest) -> None:
        self.ctx = replace(ctx, following=False)  # a read that is abandoned must not write
        self.who = who
        self.request = request
        self.targets: list[str] = []
        self.times: dict[str, datetime] = {}
        self.room_since: datetime | None = None
        self.baseline: dict[str, int | None] = {}
        self.old_mail: set[str] = set()
        self.satisfied: set[str] = set()
        self.audit_gaps: list[dict[str, object]] = []
        self.key = ""

    def validate(self) -> str:
        """Check the caller and target scope, as a wait would; the wait's canonical key."""
        records = sessions.read(self.ctx.paths)
        key, self.targets = _wait_targets(
            self.ctx, self.who, self.request, records, self.audit_gaps
        )
        if not self.targets and self.request.kind != "room":
            msg = "team has no descendants; choose a session with children"
            raise CcError(msg)
        return key

    def setup(self) -> None:
        """Take the baselines for the targets `validate` found."""
        ctx, who, request = self.ctx, self.who, self.request
        records = sessions.read(ctx.paths)
        self.times = _wait_times(ctx, who, self.targets, request.since)
        if request.kind == "room" and request.since:
            self.room_since = _wait_times(ctx, who, [""], request.since)[""]
        self.baseline = {t: _read_reply(ctx, records, t, 1)[1] for t in self.targets}
        if who.uuid:
            self.old_mail = {str(m["id"]) for m in mailbox.read_messages(ctx, who.uuid)}

    def _current(self, records: dict[str, sessions.Record]) -> dict[str, Session]:
        rows, _, _ = registry.by_conversation(core.read_sessions(self.ctx, include_all=True))
        accounts = self.ctx.config.accounts
        home = accounts.home.name if accounts else ""
        return {
            s.session_id: s
            for s in rows
            if s.session_id in records
            and (not home or records[s.session_id].owner(home) == s.account)
        }

    def _is_new(self, message: dict[str, object], sender: str) -> bool:
        if sender in self.times:
            return _after(message.get("at"), self.times[sender])
        return str(message["id"]) not in self.old_mail

    def _room_message(self, mail: list[dict[str, object]]) -> bool:
        request = self.request
        if request.kind != "room":
            return False
        return any(
            m.get("room") == request.ref
            and m.get("from") != self.who.uuid
            and (
                _after(m.get("at"), self.room_since)
                if self.room_since is not None
                else self._is_new(m, str(m.get("from")))
            )
            for m in mail
        )

    def _row(
        self,
        target: str,
        records: dict[str, sessions.Record],
        current: dict[str, Session],
        mail: list[dict[str, object]],
    ) -> dict[str, object]:
        ctx, who, request = self.ctx, self.who, self.request
        times = self.times
        row = current.get(target)
        state = str(core.effective_state(row, records.get(target)).state) if row else "stopped"
        page, marker, complete, closed_marker, closed_reply = _read_reply(ctx, records, target, 1)
        last = page["replies"]
        previous = self.baseline[target]
        closed_new = closed_marker is not None and (
            closed_reply is not None and _after(closed_reply.get("at"), times[target])
            if target in times
            else previous is None or closed_marker > previous
        )
        reply_new = marker is not None and (
            bool(last) and _after(last[-1].get("at"), times[target])
            if target in times
            else marker != previous
        )
        new = [
            str(m["id"])
            for m in mail
            if m.get("from") == target
            and self._is_new(m, target)
            and (request.kind != "room" or m.get("room") == request.ref)
        ]
        ended = state in ("idle", "stopped", "dead")
        until = request.until
        if (
            (until in ("idle", "any") and ended)
            or (
                until in ("reply", "any")
                and (closed_new or (reply_new and complete and ended and last))
            )
            or (until in ("message", "any") and new)
        ):
            self.satisfied.add(target)
        hidden = (
            request.kind == "room"
            and who.uuid
            and not lineage.in_lineage(records, who.uuid, target)
        )
        return {
            "session": target,
            "name": records[target].name,
            "state": state,
            "last_reply": None
            if hidden
            else (
                last[-1]
                if last and complete and ended
                else closed_reply
                if closed_new
                else (last[-1] if last else None)
            ),
            "new_messages": new,
        }

    def poll(self) -> tuple[list[dict[str, object]], bool]:
        ctx, who, request = self.ctx, self.who, self.request
        records = sessions.read(ctx.paths)
        pending = self.audit_gaps
        _recheck_wait_scope(
            ctx, records, who, self.targets if request.kind != "room" else [], pending
        )
        if request.kind == "room":
            self.targets = _wait_targets(ctx, who, request, records, pending)[1]
            added = _refresh_baseline(ctx, records, self.targets, self.baseline, self.satisfied)
            self.times.update(_wait_times(ctx, who, added, request.since))
        current = self._current(records)
        mail = mailbox.read_messages(ctx, who.uuid) if who.uuid else []
        room_message = self._room_message(mail)
        return [self._row(t, records, current, mail) for t in self.targets], room_message


AUDIT_FAILED = "crew audit could not be written: {why}; retry"


@dataclass(frozen=True)
class _Run:
    """One wait's context: whose it is, what it asks, and its progress notices and deadline."""

    ctx: core.Context
    who: identity.Caller | None
    request: WaitRequest
    tick: Callable[[], Awaitable[float]]
    left: Callable[[], float]

    def as_caller(self, who: identity.Caller) -> _Run:
        return replace(self, who=who)

    def label(self) -> str:
        """What a refusal's audit record names: what the caller asked for, as it was asked."""
        who = self.who.uuid if self.who else ""
        return f"{self.request.kind}:{self.request.ref or who or ''}"

    async def record(self, write: Callable[[], object]) -> None:
        """Write an audit record before the wait answers; if it cannot be written, fail.

        The write is on a thread an exit waits for (`drain_writes`). A full lane, a deadline that
        passes first or an error all end the call with an error that says so: never an answer
        without the record main would have written. A write the deadline cut off may still finish.
        """
        try:
            await _off_thread(write, self.tick, self.left, WRITES_KEY)
        except _BusyError as busy:
            raise CcError(AUDIT_FAILED.format(why="too many writes in flight")) from busy
        except _DeadlineError:
            raise CcError(AUDIT_FAILED.format(why="it took longer than the wait's time")) from None

    async def follow(self, seen: list[Session]) -> None:
        """Follow the sessions moved to another conversation (`/clear`), from a listing in hand.

        Following writes cc's records, so it is not done by a read that can be abandoned: it runs
        on the write lane, inside the wait's deadline. It is best effort, as it is for every
        command: with no room on the lane it is left for the next one.
        """
        if not seen:
            return
        try:
            await _off_thread(lambda: self.ctx.follow(seen), self.tick, self.left, WRITES_KEY)
        except _BusyError:
            _log.warning("crew_wait did not follow moved sessions: too many writes in flight")

    async def mirror(self, gaps: list[dict[str, object]]) -> None:
        """Write the audit mirrors the abandonable reads found missing."""
        if gaps:
            gaps.clear()
            await self.record(lambda: access.mirror(self.ctx))

    async def guarded[T](
        self,
        key: str,
        read: Callable[[], T],
        gaps: list[dict[str, object]] | None = None,
        found: Late[T] | None = None,
    ) -> T:
        """`_off_thread`, then the writes the read asked for; an overload refusal is audited.

        Whatever an abandoned read found to record (`gaps`, and `found`'s) is written when it
        finishes after all: one mechanism for every read.
        """
        sink = [] if gaps is None else gaps

        def late(done: Future[T]) -> Callable[[], None] | None:
            more = found(done) if found is not None else None
            if not sink and more is None:
                return None
            missing = bool(sink)
            sink.clear()

            def write() -> None:
                if missing:
                    access.mirror(self.ctx)  # idempotent: what is missing is written
                if more is not None:
                    more()

            return write

        try:
            value = await _off_thread(read, self.tick, self.left, key, late)
        except _BusyError as busy:
            # Nothing was read for this request, so the refusal says nothing about the session it
            # names, whether or not there is one.
            detail, label = str(busy), self.label()
            await self.record(lambda: mailbox.audit_refusal(self.ctx, self.who, label, detail))
            raise
        except CcError:
            await self.mirror(sink)  # a refusal still completes the audit it read
            raise
        await self.mirror(sink)
        return value


async def wait(
    ctx: core.Context,
    who: identity.Caller,
    request: WaitRequest,
    progress: Callable[[float, float], Awaitable[None]],
) -> dict[str, object]:
    return await _wait(ctx, who, request, progress)


async def wait_as_caller(
    ctx: core.Context,
    request: WaitRequest,
    progress: Callable[[float, float], Awaitable[None]],
) -> dict[str, object]:
    """`wait` for the MCP caller: who that is gets found inside the wait's deadline and progress."""
    return await _wait(ctx, None, request, progress)


async def _wait(
    ctx: core.Context,
    caller: identity.Caller | None,
    request: WaitRequest,
    progress: Callable[[float, float], Awaitable[None]],
) -> dict[str, object]:
    until, mode, timeout_s = request.until, request.mode, request.timeout_s
    if (
        request.kind not in ("session", "team", "room")
        or until not in ("idle", "reply", "message", "any")
        or mode not in ("any", "all")
        or not 1 <= timeout_s <= MAX_TIMEOUT
    ):
        msg = "invalid wait options; check kind, until, mode and timeout_s"
        raise CcError(msg)
    started = time.monotonic()
    next_progress = PROGRESS_INTERVAL

    async def tick() -> float:
        # Send any due progress notice; return the seconds until the next one is due.
        nonlocal next_progress
        elapsed = time.monotonic() - started
        if elapsed >= next_progress:
            await progress(elapsed, float(timeout_s))
            next_progress += PROGRESS_INTERVAL
        return max(0.0, next_progress - elapsed)

    def left() -> float:
        return timeout_s - (time.monotonic() - started)

    run = _Run(ctx, caller, request, tick, left)
    try:
        run, poller = await _prepare(run)
        key, gaps = poller.key, poller.audit_gaps
        await run.guarded(key, poller.setup, gaps)
        while True:
            result, room_message = await run.guarded(key, poller.poll, gaps)
            elapsed = time.monotonic() - started
            targets, satisfied = poller.targets, poller.satisfied
            done = (
                bool(satisfied)
                if mode == "any"
                else bool(targets) and len(satisfied) == len(targets)
            )
            if mode == "any" and until in ("message", "any") and room_message:
                done = True
            if done or elapsed >= timeout_s:
                return {
                    "outcome": "satisfied" if done else "timeout",
                    "waited_s": elapsed,
                    "results": result,
                }
            await asyncio.sleep(min(2, timeout_s - elapsed, await tick()))
    except _DeadlineError:
        # No rows: the poll that timed out never finished its scope recheck.
        return {"outcome": "timeout", "waited_s": time.monotonic() - started, "results": []}


async def _prepare(run: _Run) -> tuple[_Run, _Poller]:
    """Find the caller, then the wait's target (its canonical key), before any baseline is read."""
    ctx = run.ctx
    # A legacy migration of cc's records is a write: it is finished here, so no read that can be
    # abandoned does it. Nothing to migrate (the usual case) takes no write slot.
    if await run.guarded(CALLER_KEY, lambda: sessions.migration_pending(ctx.paths)):
        await run.record(lambda: sessions.read(ctx.paths))
    who = run.who
    if who is None:
        reader = replace(ctx, following=False)  # a listing that is abandoned must not write
        seen: list[Session] = []

        def mismatch_of(
            done: Future[tuple[identity.Caller, dict[str, object] | None]],
        ) -> Callable[[], None] | None:
            if done.cancelled() or done.exception() is not None:
                return None
            record = done.result()[1]
            return None if record is None else lambda: identity.write_audit(ctx, record)

        who, mismatch = await run.guarded(
            CALLER_KEY, lambda: identity.observe(reader, seen), found=mismatch_of
        )
        run = run.as_caller(who)
        # What the finished read found is written first: nothing that can time out, be cancelled
        # or fail (the follow below) stands between a read finishing and its record.
        if mismatch is not None:
            await run.record(lambda: identity.write_audit(ctx, mismatch))
        # The one listing of the wait's start finds the caller and follows what moved.
        await run.follow(seen)
    poller = _Poller(ctx, who, run.request)
    poller.key = await run.guarded(
        f"{CALLER_KEY}:{who.uuid or who.origin}", poller.validate, poller.audit_gaps
    )
    return run, poller
