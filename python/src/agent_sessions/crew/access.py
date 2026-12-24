"""Owner-controlled, append-only cross-team access requests."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from agent_sessions import core, keepalive, sessions
from agent_sessions.crew import identity, lineage, mailbox
from agent_sessions.errors import CcError

Scope = Literal["send", "wait", "replies", "events"]
SCOPES = frozenset(("send", "wait", "replies", "events"))
MAX_TTL = 1440


def audit_failure(ctx: core.Context, action: str, actor: str, target: str, error: CcError) -> None:
    identity.write_audit(
        ctx,
        {
            "event": "access-failure",
            "action": action,
            "actor": actor,
            "target": target,
            "reason": str(error),
            "at": datetime.now(tz=UTC).isoformat(),
        },
    )


def _valid_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    fields = ("id", "at", "kind", "caller", "caller_account", "team_root", "reason", "expires_at")
    if not all(isinstance(row.get(key), str) for key in fields):
        return False
    scopes = row.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        return False
    if any(not isinstance(scope, str) or scope not in SCOPES for scope in scopes):
        return False
    if "notice_id" in row and (
        not isinstance(row.get("notice_id"), str)
        or not row["notice_id"]
        or not isinstance(row.get("caller_name"), str)
    ):
        return False
    return all(
        datetime.fromisoformat(row[key]).utcoffset() is not None for key in ("at", "expires_at")
    )


def _parse(data: bytes) -> list[dict[str, object]]:
    msg = "invalid access record"
    if data and not data.endswith(b"\n"):
        raise ValueError(msg)
    rows = [json.loads(line) for line in data.splitlines()]
    states: dict[str, dict[str, object]] = {}
    for row in rows:
        if not _valid_row(row):
            raise ValueError(msg)
        key, kind = row["id"], row["kind"]
        previous = states.get(key)
        if kind == "request":
            if previous is not None:
                raise ValueError(msg)
        elif (
            previous is None
            or (kind in ("grant", "deny") and previous["kind"] != "request")
            or (kind == "revoke" and previous["kind"] != "grant")
            or kind not in ("grant", "deny", "revoke")
        ):
            raise ValueError(msg)
        if previous is not None and any(
            row[field] != previous[field]
            for field in ("caller", "caller_account", "team_root", "scopes", "reason")
        ):
            raise ValueError(msg)
        states[key] = row
    return rows


def _read(
    ctx: core.Context, pending: list[dict[str, object]] | None = None
) -> list[dict[str, object]]:
    """The access records, their audit mirrors completed.

    With `pending`, nothing is written: the mirrors still missing are added to it for the caller
    to write (`mirror`), so a read that may be abandoned never leaves a half-written audit line.
    """
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as error:
        msg = f"access log is unreadable at {path}; repair it"
        raise CcError(msg) from error
    try:
        rows = _parse(data)
    except (ValueError, TypeError) as error:
        msg = f"access log is unreadable at {path}; repair it"
        raise CcError(msg) from error
    if pending is None:
        _reconcile_audit(ctx, rows)
    else:
        pending.extend(_audit_gaps(ctx, rows))
    return rows


def mirror(ctx: core.Context) -> None:
    """Complete the audit mirrors of the access records (idempotent: none missing, none written)."""
    with keepalive.crew_events_lock(ctx.paths):
        _read(ctx)


def _reconcile_audit(ctx: core.Context, rows: list[dict[str, object]]) -> None:
    """Mirror durable access records in the audit log while holding the events lock."""
    for event in _audit_gaps(ctx, rows):
        identity.append_audit_locked(ctx, event)


def _audit_gaps(ctx: core.Context, rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """The audit records `rows` should have and the audit log does not (validates the log)."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    except OSError as error:
        msg = f"cannot read crew audit at {path}; repair it"
        raise CcError(msg) from error
    identity.validate_audit(data, str(path))
    events = [json.loads(line) for line in data.splitlines()]
    missing: list[dict[str, object]] = []
    for row in rows:
        wanted = {**row, "event": "access", "session": row["caller"]}
        if wanted not in events:
            missing.append(wanted)
            events.append(wanted)
    return missing


def _append(ctx: core.Context, row: dict[str, object]) -> None:
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            data = (json.dumps(row, ensure_ascii=False) + "\n").encode()
            if os.write(fd, data) != len(data):
                msg = "short write"
                raise OSError(msg)
        finally:
            os.close(fd)
        identity.append_audit_locked(ctx, {**row, "event": "access", "session": row["caller"]})
    except OSError as error:
        msg = f"cannot write access log at {path}; repair it"
        raise CcError(msg) from error


def _current(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    current: dict[str, dict[str, object]] = {}
    for row in rows:
        current[str(row["id"])] = row
    now = datetime.now(tz=UTC)
    result = []
    for row in current.values():
        status = {
            "request": "requested",
            "grant": "granted",
            "deny": "denied",
            "revoke": "revoked",
        }[str(row["kind"])]
        if status == "granted" and datetime.fromisoformat(str(row["expires_at"])) <= now:
            status = "expired"
        result.append({**row, "status": status})
    return result


def listing(ctx: core.Context, who: identity.Caller | None = None) -> list[dict[str, object]]:
    account = ""
    if who is not None:
        records = sessions.read(ctx.paths)
        mailbox.validate_caller(ctx, records, who)
        if not who.uuid or who.origin != "session":
            msg = "access requires a managed session; use the CLI as owner"
            raise CcError(msg)
        account = records[who.uuid].account
    with keepalive.crew_events_lock(ctx.paths):
        rows = _current(_read(ctx))
    if who is None:
        return rows
    return [row for row in rows if row["caller"] == who.uuid and row["caller_account"] == account]


def allowed(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    who: identity.Caller,
    target: str,
    scope: Scope,
    pending: list[dict[str, object]] | None = None,
) -> bool:
    """Whether a grant covers `target` for `scope`.

    With `pending`, nothing is written: audit mirrors still missing are added to it (`mirror`).
    """
    if not who.uuid or who.uuid not in records or target not in records or records[target].conflict:
        return False
    with keepalive.crew_events_lock(ctx.paths):
        return allowed_locked(ctx, records, who, target, scope, pending)


def allowed_locked(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    who: identity.Caller,
    target: str,
    scope: Scope,
    pending: list[dict[str, object]] | None = None,
) -> bool:
    if not who.uuid or who.uuid not in records or target not in records or records[target].conflict:
        return False
    return allowed_from_rows(_current(_read(ctx, pending)), records, who, target, scope)


def allowed_from_rows(
    rows: list[dict[str, object]],
    records: dict[str, sessions.Record],
    who: identity.Caller,
    target: str,
    scope: Scope,
) -> bool:
    if not who.uuid or who.uuid not in records or target not in records or records[target].conflict:
        return False
    return any(
        row["status"] == "granted"
        and row["caller"] == who.uuid
        and row["caller_account"] == records[who.uuid].account
        and isinstance(row["scopes"], list)
        and scope in row["scopes"]
        and target in lineage.team_of(records, str(row["team_root"]))
        for row in rows
    )


def event_checker(
    ctx: core.Context, records: dict[str, sessions.Record], who: identity.Caller
) -> Callable[[str], bool]:
    """Reuse access records only while the log is unchanged."""
    rows: list[dict[str, object]] | None = None
    signature: tuple[int, int] | None = None
    path = ctx.paths.state_dir / "crew" / "access.jsonl"

    def permitted(target: str) -> bool:
        nonlocal rows, signature
        if (
            not who.uuid
            or who.uuid not in records
            or target not in records
            or records[target].conflict
        ):
            return False
        with keepalive.crew_events_lock(ctx.paths):
            try:
                stat = path.stat()
                current_signature = (stat.st_size, stat.st_mtime_ns)
            except FileNotFoundError:
                current_signature = None
            except OSError as error:
                msg = f"access log is unreadable at {path}; repair it"
                raise CcError(msg) from error
            if rows is None or signature != current_signature:
                rows = _read(ctx)
                signature = current_signature
            return allowed_from_rows(_current(rows), records, who, target, "events")

    return permitted


def request(
    ctx: core.Context,
    who: identity.Caller,
    team: str,
    scopes: list[Scope],
    reason: str,
    ttl_minutes: int,
) -> dict[str, object]:
    try:
        return _request(ctx, who, team, scopes, reason, ttl_minutes)
    except CcError as error:
        audit_failure(ctx, "request", core.caller_label(who), team, error)
        raise


def _request(
    ctx: core.Context,
    who: identity.Caller,
    team: str,
    scopes: list[Scope],
    reason: str,
    ttl_minutes: int,
) -> dict[str, object]:
    records = sessions.read(ctx.paths)
    mailbox.validate_caller(ctx, records, who)
    if not who.uuid or who.origin != "session":
        msg = "access requires a managed session caller"
        raise CcError(msg)
    named = mailbox.resolve(ctx, records, team)
    root = lineage.team_root_of(records, named)
    # Judge necessity by the member asked for: a cousin under a shared ancestor still needs access.
    if lineage.in_lineage(records, who.uuid, named):
        msg = "team is already in your lineage; access is unnecessary"
        raise CcError(msg)
    if (
        not scopes
        or any(scope not in SCOPES for scope in scopes)
        or not reason.strip()
        or not 1 <= ttl_minutes <= MAX_TTL
    ):
        msg = "choose scopes, a reason, and a TTL between 1 and 1440 minutes"
        raise CcError(msg)
    now = datetime.now(tz=UTC)
    row: dict[str, object] = {
        "id": str(uuid4()),
        "at": now.isoformat(),
        "kind": "request",
        "caller": who.uuid,
        "caller_account": records[who.uuid].account,
        "team_root": root,
        "scopes": list(dict.fromkeys(scopes)),
        "reason": reason,
        "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(),
        "notice_id": str(uuid4()),
        "caller_name": records[who.uuid].name,
    }
    with keepalive.crew_events_lock(ctx.paths):
        rows = _read(ctx)
        _reconcile_notices_locked(ctx, rows)
        notice = _notice(row)
        mailbox.check_sender_limits_locked(ctx, root, notice)
        # Reserve the throttle slot before the request is durable, so recovery never delivers a
        # notice the throttle has not counted; give it back if the request is not written.
        mailbox.record_send_locked(ctx, notice)
        try:
            _append(ctx, row)
        except Exception:
            # Release only when the request is visibly not durable; unreadable keeps the slot.
            try:
                durable = any(r.get("id") == row["id"] for r in _read(ctx))
            except CcError:
                durable = True
            if not durable:
                mailbox.release_send_locked(ctx, notice)
            raise
    reconcile_notices(ctx)
    return {"id": row["id"], "status": "requested"}


def reconcile_notices(ctx: core.Context) -> None:
    """Complete each durable request's notice, idempotently, under the events lock."""
    with keepalive.crew_events_lock(ctx.paths):
        _reconcile_notices_locked(ctx, _read(ctx))


def _notice(row: dict[str, object]) -> dict[str, object]:
    scopes = row["scopes"]
    if not isinstance(scopes, list):
        msg = "access notice scopes are unreadable; repair access log"
        raise CcError(msg)
    return {
        "kind": "message",
        "id": row["notice_id"],
        "at": row["at"],
        "from": row["caller"],
        "from_name": row["caller_name"],
        "to": row["team_root"],
        "room": None,
        "body": f"[access requested] {row['caller_name']} asks for "
        f"{', '.join(str(scope) for scope in scopes)} on your team: {row['reason']}",
        "reply_to": None,
        "on_stopped": "queue",
    }


def _reconcile_notices_locked(ctx: core.Context, rows: list[dict[str, object]]) -> None:
    for row in rows:
        if row["kind"] == "request" and "notice_id" in row:
            mailbox.queue_system_message(ctx, str(row["team_root"]), _notice(row))


def decide(
    ctx: core.Context, key: str, kind: Literal["grant", "deny", "revoke"], ttl: int | None = None
) -> dict[str, object]:
    try:
        return _decide(ctx, key, kind, ttl)
    except CcError as error:
        audit_failure(ctx, kind, "cli", key, error)
        raise


def _decide(
    ctx: core.Context, key: str, kind: Literal["grant", "deny", "revoke"], ttl: int | None = None
) -> dict[str, object]:
    if ttl is not None and not 1 <= ttl <= MAX_TTL:
        msg = "TTL must be between 1 and 1440 minutes"
        raise CcError(msg)
    with keepalive.crew_events_lock(ctx.paths):
        rows = _current(_read(ctx))
        matches = [row for row in rows if row["id"] == key or str(row["id"]).startswith(key)]
        if len(matches) != 1:
            msg = "request ID is missing or ambiguous; specify its full ID"
            raise CcError(msg)
        row = matches[0]
        expected = "granted" if kind == "revoke" else "requested"
        if row["status"] != expected and not (kind == "revoke" and row["status"] == "expired"):
            msg = f"request is not {expected}; inspect access status"
            raise CcError(msg)
        now = datetime.now(tz=UTC)
        row = {k: v for k, v in row.items() if k != "status"}
        row.update({"kind": kind, "at": now.isoformat()})
        if kind == "grant":
            if ttl is None:
                original_at = datetime.fromisoformat(str(matches[0]["at"]))
                duration = datetime.fromisoformat(str(matches[0]["expires_at"])) - original_at
            else:
                duration = timedelta(minutes=ttl)
            row["expires_at"] = (now + duration).isoformat()
        _append(ctx, row)
    return row
