"""Durable escalation history, raised by the supervisor's crew pass."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from datetime import UTC, datetime
from uuid import uuid4

from agent_sessions import core, keepalive, registry, sessions
from agent_sessions.claude import view
from agent_sessions.claude.state import State
from agent_sessions.crew import approvals, identity, lineage, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError


def request_text(rows: tuple[str, ...], kind: str) -> str:
    """Extract the visible prompt and options from a waiting screen."""
    lines = [row.rstrip() for row in rows]

    def separator(row: str) -> bool:
        return bool(row.strip()) and all("\u2500" <= c <= "\u257f" or c.isspace() for c in row)

    starts = [i for i, row in enumerate(lines) if row.strip().startswith("Do you want to")]
    if starts and kind == view.PERMISSION:
        start = starts[-1]
        # Permission screens show the tool and its input immediately above the question.
        preceding = start - 1
        while preceding >= 0 and not lines[preceding].strip():
            preceding -= 1
        while (
            preceding >= 0
            and lines[preceding].strip()
            and set(lines[preceding].strip()) != {"\u2500"}
        ):
            preceding -= 1
        start = min(start, preceding + 1)
    else:
        options = [i for i, row in enumerate(lines) if re.match("\\s*[\u276f ]*1\\.\\s+", row)]
        if not options:
            return ""
        start = options[-1] - 1
        while start >= 0 and not lines[start].strip():
            start -= 1
        while start > 0 and lines[start - 1].strip():
            start -= 1
    ends = [i for i in range(start, len(lines)) if "Esc to cancel" in lines[i]]
    end = ends[0] + 1 if ends else len(lines)
    text = "\n".join(row for row in lines[start:end] if not separator(row)).strip()
    return text.encode()[:1024].decode("utf-8", errors="ignore")


def _parse(data: bytes) -> list[dict[str, object]]:
    if data and not data.endswith(b"\n"):
        msg = "incomplete escalation record; repair the file"
        raise SourceUnreadableError(msg)
    result: list[dict[str, object]] = []
    for line in data.splitlines():
        value = json.loads(line)
        if (
            not isinstance(value, dict)
            or any(
                not isinstance(value.get(key), str)
                for key in ("id", "at", "session", "name", "request", "attach_cmd", "status")
            )
            or value.get("status") not in ("open", "resolved", "expired")
            or not value.get("request")
            or "parent" not in value
            or "resolved_at" not in value
            or (value.get("parent") is not None and not isinstance(value.get("parent"), str))
            or (
                value.get("resolved_at") is not None
                and not isinstance(value.get("resolved_at"), str)
            )
        ):
            msg = "invalid escalation record; repair the file"
            raise SourceUnreadableError(msg)
        if datetime.fromisoformat(str(value["at"])).utcoffset() is None:
            msg = "invalid escalation timestamp; repair the file"
            raise SourceUnreadableError(msg)
        result.append(value)
    return result


def _read(ctx: core.Context) -> list[dict[str, object]]:
    path = ctx.paths.state_dir / "crew" / "escalations.jsonl"
    try:
        return _parse(path.read_bytes())
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as error:
        msg = f"cannot read crew escalations {path}: {error}; repair the file"
        raise SourceUnreadableError(msg) from error


def _latest(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return list({str(record["id"]): record for record in records}.values())


def _write(ctx: core.Context, record: dict[str, object]) -> None:
    try:
        mailbox.append_record(ctx.paths.state_dir / "crew" / "escalations.jsonl", record)
        identity.append_audit_locked(ctx, {**record, "kind": "escalation"})
    except OSError as error:
        msg = f"cannot write crew escalation: {error}; repair permissions and retry"
        raise CcError(msg) from error


def _reconcile_audit(ctx: core.Context, history: list[dict[str, object]]) -> None:
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        data = path.read_bytes() if path.exists() else b""
        identity.validate_audit(data, str(path))
        events = [json.loads(line) for line in data.splitlines()]
    except OSError as error:
        msg = f"cannot read crew audit {path}: {error}; repair permissions and retry"
        raise CcError(msg) from error
    for event in events:
        if event.get("kind") == "escalation":
            try:
                _parse((json.dumps(event) + "\n").encode())
            except (ValueError, TypeError, SourceUnreadableError) as error:
                msg = f"invalid escalation audit at {path}; repair the file"
                raise SourceUnreadableError(msg) from error
    seen = {
        (e.get("id"), e.get("status"), e.get("resolved_at"))
        for e in events
        if e.get("kind") == "escalation"
    }
    for item in history:
        key = (item["id"], item["status"], item["resolved_at"])
        if key not in seen:
            identity.append_audit_locked(ctx, {**item, "kind": "escalation"})
            seen.add(key)


def pending(
    ctx: core.Context,
    who: identity.Caller | None = None,
    reads: registry.Reading | None = None,
) -> list[dict[str, object]]:
    records = sessions.read(ctx.paths)
    if who:
        mailbox.validate_caller(ctx, records, who, reads)
    with keepalive.crew_events_lock(ctx.paths):
        current = _latest(_read(ctx))
    now = datetime.now(tz=UTC).timestamp()
    items = [
        {
            **item,
            "age": core.age(int(datetime.fromisoformat(str(item["at"])).timestamp() * 1000), now),
        }
        for item in current
        if item["status"] == "open"
        and (not who or not who.uuid or lineage.in_lineage(records, who.uuid, str(item["session"])))
    ]
    for item in approvals.list_requests(ctx, ctx.config.crew.approval_timeout_s):
        child = str(item["child"])
        if item["status"] != "open" or (
            who and who.uuid and not lineage.in_lineage(records, who.uuid, child)
        ):
            continue
        record = records.get(child)
        items.append(
            {
                **item,
                "session": child,
                "name": record.name if record else child,
                "age": core.age(
                    int(datetime.fromisoformat(str(item["at"])).timestamp() * 1000), now
                ),
                "request": f"[approval needed {str(item['id'])[:8]}] {item['tool_name']}",
                "attach_cmd": f"ccs crew approve {str(item['id'])[:8]}",
            }
        )
    return items


def _requests(
    ctx: core.Context, records: dict[str, sessions.Record], observed: dict[str, core.Session]
) -> dict[str, str]:
    requests: dict[str, str] = {}
    for uuid, record in records.items():
        session = observed.get(uuid)
        if not record.crew or not session or not session.live or session.state is not State.WAITING:
            continue
        if record.conflict or not sessions.managed(
            records,
            uuid,
            session.account,
            ctx.config.accounts.home.name if ctx.config.accounts else "",
        ):
            msg = "crew session identity is ambiguous; repair sessions.json"
            raise CcError(msg)
        if record.crew.parent and lineage.parent_of(records, uuid) != record.crew.parent:
            msg = "crew parent is not managed; repair lineage"
            raise CcError(msg)
        try:
            peeked = core.peek(ctx, uuid)
            request = request_text(peeked.rows, peeked.view.kind)
            if request:
                requests[uuid] = request
        except CcError:
            continue
    return requests


def _observed(
    live: list[core.Session], records: dict[str, sessions.Record], home: str
) -> dict[str, core.Session]:
    observed: dict[str, core.Session] = {}
    for session in live:
        uuid = session.session_id
        record = records.get(uuid)
        if not record or session.account != record.owner(home):
            continue
        previous = observed.get(uuid)
        if previous is None or (not session.live, -(session.started_at_ms or 0)) < (
            not previous.live,
            -(previous.started_at_ms or 0),
        ):
            observed[uuid] = session
    return observed


def tick(
    ctx: core.Context, live: list[core.Session], now: float, unreadable: dict[str, str]
) -> None:
    records = sessions.read(ctx.paths)
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    observed = _observed(live, records, home)
    requests = _requests(ctx, records, observed)
    timestamp = datetime.fromtimestamp(now, tz=UTC).isoformat()
    with keepalive.crew_events_lock(ctx.paths):
        history = _read(ctx)
        _reconcile_audit(ctx, history)
        current = _latest(history)
        for item in current:
            if item["status"] == "resolved" or item.get("resolved_at"):
                continue
            session = observed.get(str(item["session"]))
            expired = (
                now - datetime.fromisoformat(str(item["at"])).timestamp() >= mailbox.EXPIRY_SECONDS
            )
            record = records.get(str(item["session"]))
            resolved = bool(
                record
                and not record.conflict
                and record.owner(home) not in unreadable
                and (session is None or not session.live or session.state is not State.WAITING)
            )
            if resolved or (expired and item["status"] == "open"):
                _write(
                    ctx,
                    {
                        **item,
                        "status": "expired"
                        if item["status"] == "expired" or (expired and not resolved)
                        else "resolved",
                        "resolved_at": timestamp if resolved else None,
                    },
                )
        for uuid, request in requests.items():
            # A pair remains deduplicated until a resolved record marks the end of waiting.
            previous = [r for r in history if r["session"] == uuid]
            last_end = max(
                (
                    i
                    for i, r in enumerate(previous)
                    if r["status"] == "resolved" or r.get("resolved_at")
                ),
                default=-1,
            )
            digest = hashlib.sha256(request.encode()).hexdigest()
            if any(
                hashlib.sha256(str(r["request"]).encode()).hexdigest() == digest
                for r in previous[last_end + 1 :]
            ):
                continue
            record = records[uuid]
            name = observed[uuid].name or uuid
            parent = record.crew.parent if record.crew else None
            cmd = f"ccs attach {shlex.quote(uuid)}"
            item: dict[str, object] = {
                "id": str(uuid4()),
                "at": timestamp,
                "session": uuid,
                "name": name,
                "parent": parent,
                "request": request,
                "attach_cmd": cmd,
                "status": "open",
                "resolved_at": None,
            }
            _write(ctx, item)
        # Reconcile notices on every tick: a previous write may have failed after the
        # escalation was recorded but before its mailbox entry was durable.
        for item in _latest(_read(ctx)):
            parent = item["parent"]
            if not isinstance(parent, str) or item["status"] != "open":
                continue
            if parent not in records or records[parent].conflict:
                msg = "crew parent is not managed; repair lineage"
                raise CcError(msg)
            request = str(item["request"])
            message: dict[str, object] = {
                "kind": "message",
                "id": str(item["id"]),
                "at": item["at"],
                "from": "cc",
                "from_name": "cc",
                "to": parent,
                "room": None,
                "body": (
                    f"[approval needed] {item['name']} asks: {request.splitlines()[0]} "
                    f"— attach with: {item['attach_cmd']}"
                ),
                "reply_to": None,
            }
            mailbox.queue_system_message(ctx, parent, message)
