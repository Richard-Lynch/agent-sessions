"""Open, durable crew rooms. All mutations share the crew events lock."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from agent_sessions import keepalive, sessions
from agent_sessions.claude.state import Session, State
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError

if TYPE_CHECKING:
    from agent_sessions import core


def path(ctx: core.Context, name: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name, flags=re.ASCII):
        msg = "invalid room name; use lowercase letters, digits and hyphens (up to 40)"
        raise CcError(msg)
    return ctx.paths.state_dir / "crew" / "rooms" / f"{name}.json"


def read(ctx: core.Context, name: str) -> dict[str, object] | None:
    file = path(ctx, name)
    try:
        data = json.loads(file.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        msg = f"cannot read room {name}: {error}; repair it"
        raise SourceUnreadableError(msg) from error
    if (
        not isinstance(data, dict)
        or data.get("name") != name
        or not all(isinstance(data.get(k), str) for k in ("created_at", "created_by", "topic"))
        or not isinstance(data.get("members"), list)
        or not all(
            isinstance(m, dict)
            and all(isinstance(m.get(k), str) for k in ("uuid", "name", "joined_at"))
            for m in data["members"]
        )
    ):
        msg = f"cannot read room {name}: invalid record; repair it"
        raise SourceUnreadableError(msg)
    return data


def members(room: dict[str, object]) -> list[dict[str, str]]:
    value = room["members"]
    if not isinstance(value, list):
        msg = "invalid room members; repair room file"
        raise CcError(msg)
    return [dict(m) for m in value]


def visible_members(
    ctx: core.Context, room: dict[str, object], observed: list[Session]
) -> list[dict[str, str]]:
    """Show current members without changing durable membership."""
    records = sessions.read(ctx.paths)
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    result = []
    for member in members(room):
        candidates = [
            s
            for s in observed
            if s.session_id == member["uuid"]
            and sessions.managed(records, s.session_id, s.account, home)
        ]
        live = next((s for s in candidates if s.live), None)
        if live is not None and live.state not in (State.STOPPED, State.DEAD, State.FAILED):
            result.append({**member, "state": live.state.value})
    return result


def require_session(ctx: core.Context, who: identity.Caller) -> dict[str, sessions.Record]:
    if not who.uuid:
        msg = "room membership requires a managed session caller"
        raise CcError(msg)
    records = sessions.read(ctx.paths)
    mailbox.validate_caller(ctx, records, who)
    return records


def _save(ctx: core.Context, name: str, data: dict[str, object]) -> None:
    file = path(ctx, name)
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        file.parent.chmod(0o700)
        temp = file.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False)
        Path(temp).replace(file)
    except OSError as error:
        msg = f"cannot write room {name}: {error}; repair permissions"
        raise CcError(msg) from error


def files(ctx: core.Context, suffix: str) -> list[Path]:
    directory = ctx.paths.state_dir / "crew" / "rooms"
    try:
        return sorted(p for p in directory.iterdir() if p.suffix == suffix)
    except FileNotFoundError:
        return []
    except OSError as error:
        msg = f"cannot list rooms: {error}; repair permissions"
        raise SourceUnreadableError(msg) from error


def reconcile(ctx: core.Context, name: str, data: dict[str, object]) -> None:
    pending = data.get("pending_events", [])
    if not isinstance(pending, list) or any(not isinstance(e, dict) for e in pending):
        msg = "invalid pending room events; repair room file"
        raise SourceUnreadableError(msg)
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        content = audit.read_bytes()
    except FileNotFoundError:
        content = b""
    except OSError as error:
        msg = f"cannot read crew audit: {error}"
        raise SourceUnreadableError(msg) from error
    identity.validate_audit(content, str(audit))
    existing = [json.loads(line) for line in content.splitlines()]
    for event in pending:
        if event not in existing:
            identity.append_audit_locked(ctx, event)
    if pending:
        data.pop("pending_events", None)
        _save(ctx, name, data)


def _change(
    ctx: core.Context, name: str, data: dict[str, object], events: list[dict[str, object]]
) -> None:
    # Validate the audit before committing the room mutation.
    reconcile(ctx, name, data)
    data["pending_events"] = events
    _save(ctx, name, data)
    reconcile(ctx, name, data)


def join(ctx: core.Context, who: identity.Caller, name: str, topic: str = "") -> dict[str, object]:
    try:
        return _join(ctx, who, name, topic)
    except CcError as error:
        _audit_failure(ctx, who, name, "room-join", error)
        raise


def _audit_failure(
    ctx: core.Context, who: identity.Caller, name: str, action: str, error: CcError
) -> None:
    try:
        with keepalive.crew_events_lock(ctx.paths):
            identity.append_audit_locked(
                ctx,
                {
                    "kind": "failure",
                    "action": action,
                    "room": name,
                    "session": who.uuid or "cli",
                    "at": datetime.now(tz=UTC).isoformat(),
                    "detail": str(error),
                },
            )
    except OSError as audit_error:
        msg = f"cannot write crew audit: {audit_error}; repair permissions and retry"
        raise CcError(msg) from audit_error


def _join(ctx: core.Context, who: identity.Caller, name: str, topic: str) -> dict[str, object]:
    records = require_session(ctx, who)
    if who.uuid is None:
        msg = "room membership requires a managed session caller"
        raise CcError(msg)
    with keepalive.crew_events_lock(ctx.paths):
        data: dict[str, object] | None = read(ctx, name)
        if data is not None:
            reconcile(ctx, name, data)
        now = datetime.now(tz=UTC).isoformat()
        created = data is None
        if data is None:
            new_room: dict[str, object] = {
                "name": name,
                "created_at": now,
                "created_by": who.uuid,
                "topic": topic,
                "members": [],
            }
            data = new_room
        entries = members(data)
        if not any(m["uuid"] == who.uuid for m in entries):
            if len(entries) >= ctx.config.crew.max_room_members:
                msg_0 = "room is full; increase [crew] max_room_members or leave a room"
                raise CcError(msg_0)
            entries.append({"uuid": who.uuid, "name": records[who.uuid].name, "joined_at": now})
            data["members"] = entries
            events: list[dict[str, object]] = []
            if created:
                events.append(
                    {
                        "kind": "room-create",
                        "room": name,
                        "session": who.uuid,
                        "at": now,
                        "event_id": str(uuid4()),
                    }
                )
            events.append(
                {
                    "kind": "room-join",
                    "room": name,
                    "session": who.uuid,
                    "at": now,
                    "event_id": str(uuid4()),
                }
            )
            _change(ctx, name, data, events)
        return data


def leave(ctx: core.Context, who: identity.Caller, name: str) -> dict[str, object]:
    try:
        return _leave(ctx, who, name)
    except CcError as error:
        _audit_failure(ctx, who, name, "room-leave", error)
        raise


def _leave(ctx: core.Context, who: identity.Caller, name: str) -> dict[str, object]:
    require_session(ctx, who)
    with keepalive.crew_events_lock(ctx.paths):
        data = read(ctx, name)
        if data is None:
            msg = "room does not exist; join it first"
            raise CcError(msg)
        reconcile(ctx, name, data)
        entries = members(data)
        remaining = [m for m in entries if m["uuid"] != who.uuid]
        if len(remaining) != len(entries):
            data["members"] = remaining
            _change(
                ctx,
                name,
                data,
                [
                    {
                        "kind": "room-leave",
                        "room": name,
                        "session": who.uuid,
                        "at": datetime.now(tz=UTC).isoformat(),
                        "event_id": str(uuid4()),
                    },
                ],
            )
        return data


def _validate_history(content: bytes) -> None:
    if content and not content.endswith(b"\n"):
        msg = "incomplete record"
        raise ValueError(msg)


def _validate_values(values: list[object]) -> None:
    if any(
        not isinstance(value, dict)
        or value.get("kind") != "message"
        or not all(
            isinstance(value.get(key), str)
            for key in ("id", "room_msg_id", "at", "from", "from_name", "room", "body")
        )
        for value in values
    ):
        msg = "invalid record"
        raise ValueError(msg)


def history(ctx: core.Context, name: str) -> list[dict[str, object]]:
    file = path(ctx, name).with_suffix(".jsonl")
    try:
        content = file.read_bytes()
        _validate_history(content)
        values: list[object] = [json.loads(line) for line in content.splitlines()]
        _validate_values(values)
        return [dict(v) for v in values if isinstance(v, dict)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        msg = f"cannot read room history {name}: {error}; repair it"
        raise SourceUnreadableError(msg) from error


def list_rooms(
    ctx: core.Context, who: identity.Caller, *, joined_only: bool = False
) -> list[dict[str, object]]:
    if who.uuid:
        require_session(ctx, who)
    elif joined_only:
        msg = "joined_only requires a session caller"
        raise CcError(msg)
    try:
        room_files = files(ctx, ".json")
        result = []
        for file in room_files:
            data = read(ctx, file.stem)
            if data is None:
                continue
            entries = members(data)
            if joined_only and not any(m["uuid"] == who.uuid for m in entries):
                continue
            messages = history(ctx, file.stem)
            result.append(
                {
                    "name": file.stem,
                    "topic": data["topic"],
                    "member_count": len(entries),
                    "last_message_at": messages[-1].get("at") if messages else None,
                }
            )
    except OSError as error:
        msg = f"cannot list rooms: {error}; repair permissions"
        raise SourceUnreadableError(msg) from error
    return result


def empty_old(ctx: core.Context) -> list[str]:
    result = []
    for file in files(ctx, ".json"):
        data = read(ctx, file.stem)
        if data and not members(data):
            try:
                created = datetime.fromisoformat(str(data["created_at"]))
                if created < datetime.now(tz=UTC) - timedelta(days=7):
                    result.append(file.stem)
            except (ValueError, TypeError) as error:
                msg = f"invalid room timestamp: {file}; repair it"
                raise SourceUnreadableError(msg) from error
    return sorted(result)
