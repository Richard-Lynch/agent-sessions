"""Durable, locked permission request history."""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from agent_sessions import accounts, core, keepalive, sessions
from agent_sessions.crew import identity, lineage, mailbox, permissions
from agent_sessions.errors import CcError, SourceUnreadableError

INPUT_LIMIT = 4096


def hook_settings() -> dict[str, object]:
    """Settings supplied to Claude as an additional settings layer."""
    executable = str((Path(sys.executable).parent / "ccs").absolute())
    return {
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{shlex.quote(executable)} crew _approval-hook",
                            "timeout": 600,
                        }
                    ],
                }
            ]
        }
    }


def settings_file(ctx: core.Context, child: str) -> str:
    """Write the private settings layer while holding the crew lock."""
    path = ctx.paths.state_dir / "crew" / "settings" / f"{child}.json"
    try:
        with keepalive.crew_events_lock(ctx.paths):
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.parent.chmod(0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(hook_settings(), stream)
    except OSError as error:
        msg = f"cannot write crew hook settings: {error}; repair permissions"
        raise CcError(msg) from error
    return str(path)


def own_settings(ctx: core.Context, child: str, flags: list[str]) -> bool:
    """Recognize only the exact, unmodified settings layer generated for this child."""
    path = ctx.paths.state_dir / "crew" / "settings" / f"{child}.json"
    expected = ["--settings", str(path)]
    settings_flags = [flag for flag in flags if flag.split("=", 1)[0] in accounts.SETTINGS_FLAGS]
    if settings_flags != ["--settings"]:
        return False
    index = flags.index("--settings")
    if flags[index : index + 2] != expected:
        return False
    try:
        return json.loads(path.read_text(encoding="utf-8")) == hook_settings()
    except (OSError, ValueError):
        return False


def _parse(data: bytes) -> list[dict[str, object]]:
    msg = "crew approvals are unreadable; repair the file"
    if data and not data.endswith(b"\n"):
        raise SourceUnreadableError(msg)
    history: list[dict[str, object]] = []
    for line in data.splitlines():
        item = json.loads(line)
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str)
            for key in ("id", "at", "child", "tool_name", "permission_mode", "status")
        ):
            raise SourceUnreadableError(msg)
        if item["status"] not in {"open", "approved", "denied", "expired"}:
            raise SourceUnreadableError(msg)
        if "parent" not in item or (
            item["parent"] is not None and not isinstance(item["parent"], str)
        ):
            raise SourceUnreadableError(msg)
        if "tool_input" not in item or datetime.fromisoformat(item["at"]).utcoffset() is None:
            raise SourceUnreadableError(msg)
        history.append(item)
    return history


def _read(ctx: core.Context) -> list[dict[str, object]]:
    path = ctx.paths.state_dir / "crew" / "approvals.jsonl"
    try:
        return _parse(path.read_bytes())
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as error:
        msg = f"crew approvals at {path} are unreadable; repair the file"
        raise SourceUnreadableError(msg) from error


def _write(ctx: core.Context, item: dict[str, object]) -> None:
    try:
        _reconcile_audit(ctx)
        mailbox.append_record(ctx.paths.state_dir / "crew" / "approvals.jsonl", item)
        identity.append_audit_locked(ctx, {**item, "kind": "approval"})
    except OSError as error:
        msg = f"cannot write crew approval: {error}; repair permissions"
        raise CcError(msg) from error


def _reconcile_audit(ctx: core.Context) -> None:
    """Repair a missing audit append after an interrupted two-file write."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    except OSError as error:
        msg = f"cannot read crew audit {path}: {error}; repair the file"
        raise CcError(msg) from error
    identity.validate_audit(data, str(path))
    events = [json.loads(line) for line in data.splitlines()]
    for event in events:
        if event.get("kind") == "approval":
            try:
                _parse((json.dumps(event) + "\n").encode())
            except (ValueError, TypeError, SourceUnreadableError) as error:
                msg = f"crew audit at {path} is unreadable; repair the file"
                raise SourceUnreadableError(msg) from error
    seen = {
        (event.get("id"), event.get("status"))
        for event in events
        if event.get("kind") == "approval"
    }
    for item in _read(ctx):
        key = (item["id"], item["status"])
        if key not in seen:
            identity.append_audit_locked(ctx, {**item, "kind": "approval"})
            seen.add(key)


def _current(ctx: core.Context) -> list[dict[str, object]]:
    return list({str(item["id"]): item for item in _read(ctx)}.values())


def create(
    ctx: core.Context, child: str, parent: str | None, tool: str, tool_input: object, mode: str
) -> dict[str, object]:
    """Record a request. Input is bounded even for arbitrary JSON values."""
    encoded = json.dumps(tool_input, ensure_ascii=False).encode()
    bounded: object = tool_input
    if len(encoded) > INPUT_LIMIT:
        bounded = encoded[: INPUT_LIMIT // 6 - 2].decode("utf-8", errors="ignore")
    item: dict[str, object] = {
        "id": str(uuid4()),
        "at": sessions.now_iso(),
        "child": child,
        "parent": parent,
        "tool_name": tool,
        "tool_input": bounded,
        "permission_mode": mode,
        "status": "open",
    }
    with keepalive.crew_events_lock(ctx.paths):
        _read(ctx)
        _write(ctx, item)
    return item


def list_requests(ctx: core.Context, timeout: int) -> list[dict[str, object]]:
    """Return latest records, expiring overdue open requests under the same lock."""
    with keepalive.crew_events_lock(ctx.paths):
        _reconcile_audit(ctx)
        current = _current(ctx)
        now = datetime.now(tz=UTC)
        for index, item in enumerate(current):
            if (
                item["status"] == "open"
                and (now - datetime.fromisoformat(str(item["at"]))).total_seconds() >= timeout
            ):
                expired = {**item, "status": "expired", "approver": "timeout"}
                _write(ctx, expired)
                current[index] = expired
        return current


def decide(
    ctx: core.Context, ref: str, status: str, approver: str, timeout: int, reason: str = ""
) -> dict[str, object]:
    """Atomically decide a request; an expired or already decided request cannot change."""
    if status not in {"approved", "denied"} or not ref:
        msg = "invalid approval decision; supply an id and approve or deny"
        raise CcError(msg)
    with keepalive.crew_events_lock(ctx.paths):
        matches = [item for item in _current(ctx) if str(item["id"]).startswith(ref)]
        if len(matches) != 1:
            msg = "approval id is missing or ambiguous; choose a unique id"
            raise CcError(msg)
        item = matches[0]
        if (
            item["status"] == "open"
            and (datetime.now(tz=UTC) - datetime.fromisoformat(str(item["at"]))).total_seconds()
            >= timeout
        ):
            item = {**item, "status": "expired", "approver": "timeout"}
            _write(ctx, item)
        if item["status"] != "open":
            msg = "approval already decided or expired; choose an open request"
            raise CcError(msg)
        item = {**item, "status": status, "approver": approver, "reason": reason}
        _write(ctx, item)
        return item


def parent_requests(ctx: core.Context, who: identity.Caller) -> list[dict[str, object]]:
    """Return only requests belonging to the validated caller's direct children."""
    records = sessions.read(ctx.paths)
    if who.origin != "session" or not who.uuid:
        msg = "cannot establish parent identity; use a managed session"
        raise CcError(msg)
    mailbox.validate_caller(ctx, records, who)
    children = set(lineage.children_of(records, who.uuid))
    return [
        item
        for item in list_requests(ctx, ctx.config.crew.approval_timeout_s)
        if item["parent"] == who.uuid and item["child"] in children
    ]


def parent_decide(
    ctx: core.Context,
    who: identity.Caller | Callable[[], identity.Caller],
    ref: str,
    status: str,
    reason: str = "",
) -> dict[str, object]:
    """Decide a direct child's request only within the parent's permission ceiling.

    `who` may be a resolver: a failure to identify the caller is then audited as a refusal too.
    """
    caller: identity.Caller | None = None
    try:
        caller = who() if callable(who) else who
        return _parent_decide(ctx, caller, ref, status, reason)
    except CcError as error:
        identity.write_audit(
            ctx,
            {
                "kind": "approval-refusal",
                "at": sessions.now_iso(),
                "actor": (caller.uuid or caller.origin) if caller else core.caller_label(None),
                "request": ref,
                "decision": status,
                "reason": str(error),
            },
        )
        raise


def _parent_decide(
    ctx: core.Context, who: identity.Caller, ref: str, status: str, reason: str
) -> dict[str, object]:
    matches = [item for item in parent_requests(ctx, who) if str(item["id"]).startswith(ref)]
    if not ref or len(matches) != 1:
        msg = "approval is missing or not your child's; choose your child's request"
        raise CcError(msg)
    item = matches[0]
    if status == "approved":
        parents = [
            s
            for s in core.read_sessions(ctx, include_all=True)
            if s.session_id == who.uuid and s.live
        ]
        if len(parents) != 1:
            msg = "cannot establish parent identity; repair its listing"
            raise CcError(msg)
        parent = parents[0]
        try:
            mode, _ = core.crew_ceiling(ctx, parent, None)
            settings = (
                accounts.claude_paths(ctx.config, ctx.account(parent.account), ctx.paths.home).dir
                / "settings.json"
            )
            allowed = permissions.approval_allowed(mode, str(item["tool_name"]), settings)
        except CcError as error:
            msg = f"{error}; owner can run ccs crew approve {ref}"
            raise CcError(msg) from error
        if not allowed:
            msg = f"outside parent permission ceiling; owner can run ccs crew approve {ref}"
            raise CcError(msg)
    return decide(
        ctx, str(item["id"]), status, str(who.uuid), ctx.config.crew.approval_timeout_s, reason
    )


def _validate_child(ctx: core.Context, records: dict[str, sessions.Record], child: str) -> None:
    who = identity.caller(ctx)
    if who.origin != "session" or who.uuid != child:
        msg = "cannot establish child identity; hook session does not match caller"
        raise CcError(msg)
    mailbox.validate_caller(ctx, records, who)
    if (
        sum(s.live and s.session_id == child for s in core.read_sessions(ctx, include_all=True))
        != 1
    ):
        msg = "cannot establish child identity; resolve ambiguous live sessions"
        raise CcError(msg)


def hook(ctx: core.Context, payload: object) -> dict[str, object] | None:
    """Record a hook request, notify its parent, and wait for a decision."""
    if not isinstance(payload, dict):
        return None
    child = payload.get("session_id")
    tool = payload.get("tool_name")
    mode = payload.get("permission_mode")
    if not all(isinstance(value, str) and value for value in (child, tool, mode)):
        return None
    if not isinstance(child, str) or not isinstance(tool, str) or not isinstance(mode, str):
        return None
    records = sessions.read(ctx.paths)
    record = records.get(child)
    # The hook can fire while the launcher is still recording the new background job.
    for _ in range(5):
        if record is not None:
            break
        time.sleep(1)
        records = sessions.read(ctx.paths)
        record = records.get(child)
    if not record or record.conflict or not record.crew:
        msg = "cannot establish child identity; repair the managed session record"
        raise CcError(msg)
    _validate_child(ctx, records, child)
    parent = lineage.parent_of(records, child)
    if record.crew.parent and not parent:
        return None
    request = create(ctx, child, parent, tool, payload.get("tool_input"), mode)
    ref = str(request["id"])[:8]
    if parent:
        summary = json.dumps(request["tool_input"], ensure_ascii=False).replace("\n", " ")[:180]
        message: dict[str, object] = {
            "kind": "message",
            "id": str(request["id"]),
            "at": request["at"],
            "from": "cc",
            "from_name": "cc",
            "to": parent,
            "room": None,
            "body": (
                f"[approval needed {ref}] {record.name or child} wants {tool}: {summary} "
                f'— crew_approve("{ref}") / crew_deny("{ref}", reason), '
                f"or ccs crew approve {ref}"
            ),
            "reply_to": None,
        }
        with keepalive.crew_events_lock(ctx.paths):
            mailbox.queue_system_message(ctx, parent, message)
    return _wait_for_decision(ctx, str(request["id"]))


def _wait_for_decision(ctx: core.Context, request_id: str) -> dict[str, object] | None:
    while True:
        current = next(
            item
            for item in list_requests(ctx, ctx.config.crew.approval_timeout_s)
            if item["id"] == request_id
        )
        if current["status"] == "approved":
            return {"behavior": "allow"}
        if current["status"] == "denied":
            return {"behavior": "deny", "message": current.get("reason", "")}
        if current["status"] == "expired":
            return None
        time.sleep(1)
