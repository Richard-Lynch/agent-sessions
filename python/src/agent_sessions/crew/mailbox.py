"""Durable crew mail and delivery through the normal send gate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from agent_sessions import core, keepalive, registry, sessions
from agent_sessions.claude import attach_pty, process_tree, tmux
from agent_sessions.claude.state import State
from agent_sessions.crew import access, auditlog, identity, lineage, rooms
from agent_sessions.errors import (
    CcError,
    NotConfirmedError,
    SourceUnreadableError,
    StartUnknownError,
)

NOTICE_LIMIT = 700
EXPIRY_SECONDS = 86400
RETRY_LIMIT = 5
# After the same gate refusal again, wait twice as long before the next try, up to this many
# seconds: each try writes two lines to the mailbox and the audit log.
REFUSAL_BACKOFF_BASE = 15
REFUSAL_BACKOFF_MAX = 300  # a refusal that needs someone to act
REFUSAL_CLEARS_MAX = 60  # any other: it ends by itself, so it is asked again sooner
REFUSAL_FREE_TRIES = 2  # the first refusal is tried again at the next pass


def _now() -> str:
    return datetime.now(tz=UTC).isoformat()


def _path(ctx: core.Context, uuid: str) -> Path:
    try:
        uuid = str(UUID(uuid))
    except ValueError as error:
        msg = "invalid session uuid; repair sessions.json"
        raise CcError(msg) from error
    return ctx.paths.state_dir / "crew" / "mail" / f"{uuid}.jsonl"


def _append(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = (json.dumps(record, ensure_ascii=False) + "\n").encode()
        if os.write(fd, data) != len(data):
            msg = "short write"
            raise OSError(msg)
    finally:
        os.close(fd)


def _audit_record(record: dict[str, object]) -> dict[str, object]:
    audit = dict(record)
    if isinstance(audit.get("body"), str):
        body = str(audit.pop("body"))
        audit["body_length"] = len(body)
        audit["body_preview"] = body[:80]
    audit["record_kind"] = audit.get("kind")
    audit["kind"] = "mail"
    return audit


def _audit(ctx: core.Context, record: dict[str, object]) -> None:
    auditlog.append(ctx, _audit_record(record))


def _reconcile(ctx: core.Context, uuid: str) -> None:
    """Validate both destinations and mirror any interrupted mailbox writes under the lock."""
    _reconcile_records(ctx, uuid, _read(ctx, uuid))


def _reconcile_records(ctx: core.Context, uuid: str, records: list[dict[str, object]]) -> None:
    """`_reconcile` for the mailbox records already read (the caller holds the events lock).

    Each record needs one audit line, in the current form (with `session`) or the legacy one;
    equal records need as many lines. The lines come from the audit view: a full read, or only
    what was appended since the last look inside a supervisor pass.
    """
    try:
        log = auditlog.view(ctx)
        taken: Counter[str] = Counter()
        missing = []
        for record in records:
            event = _audit_record({**record, "session": uuid})
            encoded = auditlog.canonical(event)
            if log.mail[encoded] > taken[encoded]:
                taken[encoded] += 1
                continue
            legacy = auditlog.canonical(_audit_record(record))
            if log.mail[legacy] > taken[legacy]:
                taken[legacy] += 1
            else:
                missing.append(event)
        # Open the mailbox before any mutation, including reconciliation.
        mail = _path(ctx, uuid)
        mail.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mail.parent.chmod(0o700)
        mail_fd = os.open(mail, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(mail_fd)
        for event in missing:
            auditlog.append(ctx, event)
    except OSError as error:
        msg = f"cannot write crew mailbox or audit: {error}; repair permissions and retry"
        raise CcError(msg) from error


def _write(
    ctx: core.Context, uuid: str, record: dict[str, object], *, reconciled: bool = False
) -> None:
    if not reconciled:
        _reconcile(ctx, uuid)
    try:
        _append(_path(ctx, uuid), record)
        _audit(ctx, {**record, "session": uuid})
    except OSError as error:
        msg = f"cannot write crew mailbox or audit: {error}; repair permissions and retry"
        raise CcError(msg) from error


def _read(ctx: core.Context, uuid: str, *, snapshot: bool = False) -> list[dict[str, object]]:
    path = _path(ctx, uuid)
    try:
        with path.open("rb") as stream:
            content = stream.read()
        if snapshot and not content.endswith(b"\n"):
            head, delimiter, _ = content.rpartition(b"\n")
            content = head + delimiter
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, ValueError) as error:
        msg = f"cannot read crew mailbox {path}: {error}"
        raise SourceUnreadableError(msg) from error
    if content and not content.endswith(b"\n"):
        msg = f"cannot read crew mailbox {path}: incomplete final record"
        raise SourceUnreadableError(msg)
    try:
        values: list[object] = [json.loads(line) for line in content.split(b"\n")[:-1]]
    except ValueError as error:
        msg = f"cannot read crew mailbox {path}: {error}"
        raise SourceUnreadableError(msg) from error
    result: list[dict[str, object]] = []
    for value in values:
        if (
            not isinstance(value, dict)
            or value.get("kind") not in ("message", "status")
            or not isinstance(value.get("id"), str)
            or not isinstance(value.get("at"), str)
        ):
            msg = f"cannot read crew mailbox {path}: invalid record"
            raise SourceUnreadableError(msg)
        if value["kind"] == "message":
            valid = all(isinstance(value.get(k), str) for k in ("from", "from_name", "to", "body"))
        else:
            valid = value.get("status") in ("stored", "delivered", "pending", "failed", "read")
        if not valid:
            msg = f"cannot read crew mailbox {path}: invalid record"
            raise SourceUnreadableError(msg)
        result.append(value)
    return result


# A pending message whose detail starts so was never typed into its recipient, so it is tried
# again once the recipient is idle. The writer and `_messages` both use it (an older ccs knows only
# this text, so a "cannot tell" resume is written under it too).
NOT_TYPED = "resume refused: "


def _messages(ctx: core.Context, uuid: str, *, snapshot: bool = False) -> list[dict[str, object]]:
    return _fold(_read(ctx, uuid, snapshot=snapshot))


def _fold(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """The messages a mailbox's records describe, each with its latest status."""
    messages: dict[str, dict[str, object]] = {}
    for record in records:
        key = str(record["id"])
        if record["kind"] == "message":
            messages[key] = dict(record)
        elif key in messages:
            messages[key]["status"] = record.get("status")
            messages[key]["detail"] = record.get("detail")
            detail = str(record.get("detail") or "")
            if detail == "delivery attempt started":
                messages[key]["attempt_at"] = record["at"]
            elif detail.startswith("gate refused: "):
                messages[key].pop("attempt_at", None)
            elif (
                record.get("status") == "pending"
                and detail not in ("recipient stopped", "queued system notice")
                and not detail.startswith(NOT_TYPED)
                and not (detail == "" and messages[key].get("from") == "cc")
            ):
                messages[key].setdefault("attempt_at", messages[key]["at"])
            if record.get("status") == "read":
                messages[key]["read"] = True
            elif messages[key].get("delivery_status") != "delivered":
                messages[key]["delivery_status"] = record.get("status")
    return list(messages.values())


def read_messages(ctx: core.Context, uuid: str) -> list[dict[str, object]]:
    """Read a partial-tail-tolerant mailbox snapshot without changing status."""
    return _messages(ctx, uuid, snapshot=True)


def _status(
    ctx: core.Context,
    uuid: str,
    key: str,
    status: str,
    detail: str = "",
    *,
    reconciled: bool = False,
) -> None:
    _write(
        ctx,
        uuid,
        {"kind": "status", "id": key, "at": _now(), "status": status, "detail": detail},
        reconciled=reconciled,
    )


def resolve(ctx: core.Context, records: dict[str, sessions.Record], ref: str) -> str:
    """The managed session `ref` names; with `ctx.only`, one on that account.

    Another account's is named in the refusal only once nothing on this one matches `ref`.
    """
    named = [key for key, record in records.items() if ref in (key, record.name)]
    home = ctx.config.accounts.home.name if ctx.config.accounts else ""
    matches = [key for key in named if not ctx.only or records[key].owner(home) == ctx.only]
    if len(matches) == 1 and not records[matches[0]].conflict:
        return matches[0]
    if matches:
        msg = f"{ref!r} does not identify one managed session; use its uuid"
        raise CcError(msg)
    rows, aliases, bg_ids = registry.by_conversation(core.read_sessions(ctx, include_all=True))
    reg = registry.Registry(
        rows, {}, {}, [], None, aliases=aliases, bg_ids=bg_ids, managed=frozenset(records)
    )
    try:
        found = core.resolve_resumable(ref, reg, ctx.only)
    except CcError as error:
        if named:  # all on other accounts
            owners = {records[key].owner(home) for key in named}
            raise core.elsewhere_error(ref, owners, ctx.only) from error
        raise
    if found.session_id not in records or records[found.session_id].conflict:
        msg = f"{ref!r} does not identify one managed session; use its uuid"
        raise CcError(msg)
    return found.session_id


# How long a send waits for its notice to reach the recipient's transcript. Claude Code writes it as
# the turn starts or the message is queued: within half a second in real use (2026-12-16).
LANDING_WAIT = 3.0
LANDING_POLL = 0.25

# The structured reason on a status record for a send refused because the recipient is stopped;
# `crew_wait` matches it (not the prose detail): https://github.com/Richard-Lynch/agent-sessions/issues/112
REASON_RECIPIENT_STOPPED = "recipient_stopped"


def _marker(message: dict[str, object]) -> str:
    """The id marker every notice for this message starts with, however its body is shown."""
    key = str(message.get("room_msg_id") or message["id"])[:8]
    room = message.get("room")
    return f"[room {room} {key} from" if room else f"[crew mail {key} from"


def _notice(message: dict[str, object]) -> str:
    body = str(message["body"])
    key = str(message.get("room_msg_id") or message["id"])[:8]

    def safe(value: str) -> str:
        return "".join(
            c
            if not (unicodedata.category(c).startswith("C") or c in "\u2028\u2029")
            else f"\\u{ord(c):04x}"
            for c in value
        )

    sender = safe(str(message["from_name"]))[:300]
    room = message.get("room")
    header = f"[room {room} {key} from {sender}] " if room else f"[crew mail {key} from {sender}] "
    displayed = safe(body)
    if message.get("from") == "cc":
        return header + displayed
    if (
        not any(c in body for c in "\n\r\u0085\u2028\u2029")
        and len(header + displayed) <= NOTICE_LIMIT
    ):
        return header + displayed
    inbox_id = str(message["id"])[:8]
    suffix = f' … ({len(body)} chars) — read it with crew_inbox(id="{inbox_id}")'
    first = safe(body.splitlines()[0]) if body.splitlines() else ""
    return header + first[: min(200, NOTICE_LIMIT - len(header) - len(suffix))] + suffix


def _deliver(
    ctx: core.Context, uuid: str, message: dict[str, object], *, wait: float | None = None
) -> tuple[str, str]:
    """Paste the notice once; "delivered" when the transcript shows it within `wait` seconds."""
    # Record intent before the gate: a crash after typing must never cause another paste.
    attempt = _now()
    with keepalive.crew_events_lock(ctx.paths):
        _status(ctx, uuid, str(message["id"]), "pending", "delivery attempt started")
    unconfirmed = shared = ""
    try:
        shared = core.send_message(ctx, uuid, core.SendRequest(text=_notice(message))).notice
    except NotConfirmedError as error:
        unconfirmed = str(error)
    except CcError as error:
        return "pending", f"gate refused: {error}"
    # The send gate judges by the screen, where a draft, a quote or echoed output can look like
    # the notice: it says the paste went in, never that it was delivered. Only the exact notice in
    # the transcript does. Never paste again either way: `retry` looks for it later.
    # https://github.com/Richard-Lynch/agent-sessions/issues/122
    # https://github.com/Richard-Lynch/agent-sessions/issues/169
    if unconfirmed:  # the gate has already waited
        wait = 0
    elif wait is None:
        wait = LANDING_WAIT
    if _landed(ctx, uuid, {**message, "attempt_at": attempt}, wait):
        return "delivered", "observed after unconfirmed paste" if unconfirmed else shared
    reason = unconfirmed or "pasted, but not seen in the recipient's transcript yet"
    pending = f"{reason}; available in crew_inbox; do not resend"
    return "pending", f"{pending}. {shared}" if shared else pending


def _landed(ctx: core.Context, uuid: str, message: dict[str, object], wait: float) -> bool:
    """Whether the notice reaches the recipient's transcript within `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            if _observed(ctx, uuid, message):
                return True
        except CcError:  # unreadable now: `retry` reports it
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(LANDING_POLL)


def _observed(ctx: core.Context, uuid: str, message: dict[str, object]) -> bool:
    records = sessions.read(ctx.paths)
    record = records.get(uuid)
    if record is None or record.conflict:
        msg = "recipient is not managed or has conflicting accounts"
        raise CcError(msg)
    path = identity.transcript(ctx, record, uuid)
    if path is None:
        return False
    try:
        attempt = datetime.fromisoformat(str(message["attempt_at"]))
    except ValueError as error:
        msg = "cannot read crew mailbox attempt timestamp"
        raise SourceUnreadableError(msg) from error
    key = str(message.get("room_msg_id") or message["id"])[:8]
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if key not in line:  # every notice carries it: most rows need no parsing
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get("type") not in (
                        "user",
                        "queue-operation",
                    ):
                        continue
                    timestamp = datetime.fromisoformat(str(row.get("timestamp")))
                    entry = row.get("message")
                    content = (
                        entry.get("content") if isinstance(entry, dict) else row.get("content")
                    )
                    texts = (
                        [content]
                        if isinstance(content, str)
                        else (
                            [
                                block.get("text")
                                for block in content
                                if isinstance(block, dict) and block.get("type") == "text"
                            ]
                            if isinstance(content, list)
                            else []
                        )
                    )
                    notice = " ".join(_notice(message).split())
                    if timestamp >= attempt and any(
                        isinstance(text, str) and " ".join(text.split()) == notice for text in texts
                    ):
                        return True
                except (ValueError, TypeError):
                    continue
    except (OSError, UnicodeError) as error:
        msg = f"cannot read recipient transcript: {error}"
        raise CcError(msg) from error
    return False


def _targets(
    ctx: core.Context, records: dict[str, sessions.Record], who: identity.Caller, to: str
) -> list[str]:
    validate_caller(ctx, records, who)
    if to in ("parent", "team"):
        if not who.uuid:
            msg = f"{to} requires a session caller; specify a session"
            raise CcError(msg)
        if to == "parent":
            parent = lineage.parent_of(records, who.uuid)
            if not parent:
                msg = "no managed parent; specify a session"
                raise CcError(msg)
            targets = [parent]
        else:
            targets = lineage.descendants_of(records, who.uuid)
    else:
        targets = [resolve(ctx, records, to)]
    for uuid in targets:
        if (
            who.uuid
            and not lineage.in_lineage(records, who.uuid, uuid)
            and not access.allowed(ctx, records, who, uuid, "send")
        ):
            msg = "outside your lineage; use the access-request tool crew_request_access"
            raise CcError(msg)
    return targets


def validate_caller(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    who: identity.Caller,
    reads: registry.Reading | None = None,
) -> None:
    """Bind a session caller to its managed account, including environment identities."""
    if not who.uuid:
        if who.origin != "cli":
            msg = "cannot establish caller identity; use a managed session or CLI"
            raise CcError(msg)
        return
    record = records.get(who.uuid)
    if record is None or record.conflict:
        msg = "caller is not managed or has conflicting accounts; repair caller identity"
        raise CcError(msg)
    listed = (
        core.read_sessions(ctx, include_all=True)
        if reads is None
        else core.read_sessions(ctx, include_all=True, reads=reads, live_only=True)
    )
    matches = [s for s in listed if s.session_id == who.uuid and s.live]
    if who.session is not None:
        matches = [
            s
            for s in matches
            if s.pid == who.session.pid
            and s.account == who.session.account
            and s.id == who.session.id
        ]
    if len(matches) != 1:
        msg = "cannot uniquely identify the live caller session; repair its listing and retry"
        raise CcError(msg)
    core.session_account(ctx, matches[0])


def _room_files(ctx: core.Context, suffix: str, only: str | None) -> list[Path]:
    return [f for f in rooms.files(ctx, suffix) if only is None or f.stem == only]


def _reconcile_rooms(ctx: core.Context, only: str | None = None) -> None:
    """Complete durable room plans under the events lock; `only` limits it to one room.

    A send reconciles just its own room, so an unrelated room's unreadable log cannot block it; the
    retry loop reconciles them all and reports each one that is unreadable.
    """
    log = auditlog.view(ctx, create=False)
    errors: list[str] = []
    reconciled: set[str] = set()
    failed: dict[str, str] = {}
    for file in _room_files(ctx, ".json", only):
        try:
            data = rooms.read(ctx, file.stem)
            if data is not None:
                rooms.reconcile(ctx, file.stem, data)
        except (CcError, OSError) as error:
            errors.append(f"room {file.stem}: {error}")
    for file in _room_files(ctx, ".jsonl", only):
        try:
            errors.extend(_reconcile_history(ctx, file, log, reconciled, failed))
        except (CcError, OSError) as error:
            errors.append(f"room {file.stem}: {error}")
    if errors:
        raise SourceUnreadableError("; ".join(errors))


def _reconcile_history(
    ctx: core.Context,
    file: Path,
    log: auditlog.AuditLog,
    reconciled: set[str],
    failed: dict[str, str],
) -> list[str]:
    errors = []
    completed = _completed_plans(file.with_suffix(".complete"))
    for history in rooms.history(ctx, file.stem):
        if history["id"] in completed:
            continue
        try:
            plan_errors = _reconcile_plan(ctx, history, log, reconciled, failed)
            if plan_errors:
                errors.extend(f"room {file.stem} plan {history['id']}: {e}" for e in plan_errors)
            else:
                _append(file.with_suffix(".complete"), {"id": history["id"]})
        except (CcError, OSError) as error:
            errors.append(f"room {file.stem} plan {history['id']}: {error}")
    return errors


def _completed_plans(path: Path) -> set[str]:
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return set()
    if content and not content.endswith(b"\n"):
        msg = f"cannot read room completions {path}: incomplete final record"
        raise SourceUnreadableError(msg)
    try:
        values = [json.loads(line) for line in content.splitlines()]
    except ValueError as error:
        msg = f"cannot read room completions {path}: {error}"
        raise SourceUnreadableError(msg) from error
    if any(not isinstance(v, dict) or not isinstance(v.get("id"), str) for v in values):
        msg = f"cannot read room completions {path}: invalid record"
        raise SourceUnreadableError(msg)
    return {v["id"] for v in values}


def _reconcile_plan(
    ctx: core.Context,
    history: dict[str, object],
    log: auditlog.AuditLog,
    reconciled: set[str],
    failed: dict[str, str],
) -> list[str]:
    plan = history.get("recipients")
    if plan is None:
        return []
    if not isinstance(plan, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in plan.items()
    ):
        msg = "invalid room fan-out plan; repair history"
        raise SourceUnreadableError(msg)
    event = _audit_record({**history, "session": history["from"]})
    if event not in log.events:
        auditlog.append(ctx, event)
        log.refresh()
    errors = []
    for target, message_id in plan.items():
        if target in failed:
            errors.append(f"recipient {target}: {failed[target]}")
            continue
        try:
            if target not in reconciled:
                _reconcile(ctx, target)
                reconciled.add(target)
            records = _read(ctx, target)
            if not any(
                row.get("kind") == "message" and row.get("id") == message_id for row in records
            ):
                message = {k: v for k, v in history.items() if k != "recipients"}
                message.update({"id": message_id, "to": target})
                _write(ctx, target, message, reconciled=True)
            if not any(
                row.get("kind") == "status" and row.get("id") == message_id for row in records
            ):
                _status(ctx, target, message_id, "stored", reconciled=True)
        except (CcError, OSError) as error:
            failed[target] = str(error)
            errors.append(f"recipient {target}: {error}")
    return errors


def store_access_notice(
    ctx: core.Context, records: dict[str, sessions.Record], uuid: str, message: dict[str, object]
) -> None:
    """Store the informational access request notice."""
    detail = _store(ctx, records, uuid, message)
    if detail:
        raise CcError(detail)


THROTTLE_NAME = re.compile(
    r"[0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _throttle_stem(sender: str) -> str:
    """The file name (without extension) of a sender's throttle file: its uuid, else a hash."""
    try:
        return str(UUID(sender))
    except ValueError:
        return hashlib.sha256(sender.encode()).hexdigest()


def _throttle_dir(ctx: core.Context) -> Path:
    return ctx.paths.state_dir / "crew" / "throttle"


def _throttle_path(ctx: core.Context, sender: str) -> Path:
    """The sender's private throttle file, independent of every recipient mailbox."""
    return _throttle_dir(ctx) / f"{_throttle_stem(sender)}.jsonl"


def _throttle_window() -> datetime:
    return datetime.now(tz=UTC) - timedelta(seconds=60)


def _throttle_row(row: object) -> dict[str, object]:
    """A well-formed throttle row: a release `{"release": id}` or a send with an id and a time."""
    if not isinstance(row, dict):
        msg = "row is not an object"
        raise TypeError(msg)
    if "release" in row:
        if not isinstance(row["release"], str):
            msg = "release is not a string"
            raise TypeError(msg)
        return row
    for key in ("id", "at"):
        if not isinstance(row.get(key), str):
            msg = f"row has no text {key}"
            raise TypeError(msg)
    for key in ("to", "body", "room", "room_msg_id"):
        if not isinstance(row.get(key), str | None):
            msg = f"row {key} is not text"
            raise TypeError(msg)
    if _throttle_fresh(str(row["at"])) is None:
        msg = "row time is not a time with a timezone, or is more than a minute ahead"
        raise ValueError(msg)
    if "cooldown" in row and (
        row["cooldown"] is not True or not str(row["id"]).startswith("repair-")
    ):
        msg = "cooldown mark is not true on a repair row"
        raise ValueError(msg)
    return row


def _throttle_fresh(text: str) -> bool | None:
    """Is a row's time inside the window? None if some reader could not compare it (damage)."""
    try:
        at = datetime.fromisoformat(text)
        if at.utcoffset() is None:
            return None
        # More than a window ahead means the clock was set back (or the row is wrong): damage the
        # owner can repair, not a block that lasts until the clock catches up.
        if at > datetime.now(tz=UTC) + timedelta(seconds=60):
            return None
        return at > _throttle_window()
    except (ValueError, OverflowError):
        return None


def _throttle_ref(sender: str) -> str:
    """What `ccs crew repair` takes for this sender: its uuid, `cli`, else its file's name."""
    return sender if sender == "cli" or _throttle_stem(sender) == sender else _throttle_stem(sender)


def _throttle_parse(content: bytes) -> list[dict[str, object]]:
    """Every row of a throttle file, or ValueError naming what is wrong with it.

    Every line's shape is checked before anything is filtered or pruned by age: a line that is not
    a well-formed row must refuse the send, never be skipped and later rewritten away.
    """
    if content and not content.endswith(b"\n"):
        msg = "incomplete final line"
        raise ValueError(msg)
    try:
        return [_throttle_row(json.loads(line)) for line in content.splitlines()]
    except RecursionError as error:
        msg = "a line is nested too deeply"
        raise ValueError(msg) from error
    except (KeyError, TypeError, OverflowError) as error:
        raise ValueError(str(error)) from error


def _plain(text: str) -> str:
    """`text` with control characters escaped, so nothing in it can drive a terminal."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _throttle_damaged(path: Path, ref: str, detail: str) -> SourceUnreadableError:
    msg = (
        f"the send limit file {_plain(str(path))} is damaged ({_plain(detail)}), so every send "
        f"from this sender is refused. Ask the owner to run `ccs crew repair {ref}`: it keeps a "
        "copy of the damaged file and the sender then waits a full minute before sending again."
    )
    return SourceUnreadableError(msg)


def _throttle_recent(ctx: core.Context, sender: str) -> list[dict[str, object]]:
    """The sender's sends in the last minute; an unreadable line refuses the send."""
    path = _throttle_path(ctx, sender)
    try:
        content = _read_regular(path, follow=True)
    except FileNotFoundError:
        return []
    except OSError as error:
        msg = (
            f"cannot read the send limit file {path}: {error}. It is not damaged, so "
            "`ccs crew repair` will not touch it; fix its permissions or what is in its place."
        )
        raise SourceUnreadableError(msg) from error
    try:
        rows = _throttle_parse(content)
    except ValueError as error:
        raise _throttle_damaged(path, _throttle_ref(sender), str(error)) from error
    sends: dict[str, dict[str, object]] = {}
    released: set[str] = set()
    for row in rows:
        if isinstance(row.get("release"), str):
            released.add(str(row["release"]))
        elif _throttle_fresh(str(row["at"])):
            sends[str(row["id"])] = row
    return [{**row, "refused": row["id"] in released} for row in sends.values()]


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of `data`, however the kernel splits it; a stalled write is an error."""
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            msg = "short write"
            raise OSError(msg)
        remaining = remaining[written:]


def _throttle_write(ctx: core.Context, sender: str, rows: list[dict[str, object]]) -> None:
    """Replace the sender's throttle file atomically with owner-only permissions."""
    _throttle_replace(_throttle_path(ctx, sender), rows)


def _throttle_replace(path: Path, rows: list[dict[str, object]]) -> None:
    """Atomically replace a throttle file: a reader sees the old file or the new, never neither."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        # A name nobody can predict, created exclusively and without following a link: a planted
        # link at the name is never written through.
        temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, "".join(json.dumps(row) + "\n" for row in rows).encode())
            finally:
                os.close(fd)  # exactly once: a number closed twice may be another thread's file
            temp.replace(path)
        except BaseException:
            # Keep the previous throttle file: never publish a partial replacement.
            with suppress(OSError):
                temp.unlink()
            raise
    except OSError as error:
        msg = f"cannot write send throttle: {error}; repair permissions and retry"
        raise CcError(msg) from error


@dataclass(frozen=True)
class ThrottleRepair:
    """What `repair_throttle` found: the file, whether it needed repair, the copy it kept."""

    path: Path
    state: Literal["healthy", "missing", "repaired"]
    copy: Path | None = None


def _system_stem(ref: str, directory: Path) -> str | None:
    """The file stem of a sender that is not a session (`cc`, say), if it has a throttle file."""
    stem = _throttle_stem(ref)
    return stem if (directory / f"{stem}.jsonl").is_file() else None


def _throttle_stem_for(ctx: core.Context, ref: str) -> str:
    """The throttle file stem for a sender given as `cli`, a uuid, a session name or a file name.

    The result is always a name ccs makes (a canonical uuid or 64 lowercase hex digits): `ref` is
    never used as a path.
    """
    if ref == "cli":
        return _throttle_stem(ref)
    try:
        return str(UUID(ref))
    except ValueError:
        pass
    directory = _throttle_dir(ctx)
    if re.fullmatch(r"[0-9a-f]{64}", ref):
        return ref
    records = sessions.read(ctx.paths)
    named = [key for key, record in records.items() if record.name == ref]
    system = _system_stem(ref, directory)
    if len(named) > 1:
        msg = f"{ref!r} names several sessions ({', '.join(named)}); use one's uuid"
        raise CcError(msg)
    if named and system:
        msg = (
            f"{ref!r} is both a session ({named[0]}) and a sender that is not a session; "
            f"use `{named[0]}` for the session or `{system}` for the other"
        )
        raise CcError(msg)
    try:
        return resolve(ctx, records, ref)
    except CcError as error:
        if system and str(error).startswith("no session"):
            return system
        raise


def _stamp() -> str:
    return datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")


def _quarantine_copy(path: Path, content: bytes) -> Path:
    """Keep the damaged bytes beside the file under a name nothing else holds, never overwriting."""
    stamp = _stamp()
    for attempt in range(1000):
        copy = path.with_name(f"{path.name}.damaged-{stamp}{f'-{attempt}' if attempt else ''}")
        try:
            # O_EXCL: an existing copy, or a link planted at the name, is skipped, never followed.
            fd = os.open(copy, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, content)
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            with suppress(OSError):
                copy.unlink()
            raise
        os.close(fd)
        return copy
    msg = f"cannot keep a copy of {path}: too many earlier copies; remove some and retry"
    raise CcError(msg)


def _read_regular(path: Path, *, follow: bool = False) -> bytes:
    """The bytes of a regular file; FileNotFoundError if there is none.

    Opened without blocking and checked afterwards, so a named pipe fails instead of hanging. A
    link fails (ELOOP) unless `follow`: only the ordinary send reads through one, as it always did.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            msg = f"{path} is not a regular file"
            raise OSError(msg)
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read()
    finally:
        os.close(fd)


def repair_throttle(ctx: core.Context, ref: str) -> ThrottleRepair:
    """Owner repair of a damaged send limit file: keep a copy, then start a full cooldown.

    Under the sends' own lock. A healthy, missing, linked or unreadable (not damaged) file is not
    touched. The copy is written first and the new file replaces the old atomically, so a crash
    leaves the damaged file (still refusing) or the new one, never a missing file (which would mean
    no limit).

    The new file holds `max_sends_per_minute` send rows stamped now, each marked `cooldown`. This
    version refuses every send while a marked row is inside the window, whatever limit its process
    is configured with. A version that predates the mark counts the rows only, so it waits a full
    window only if its own limit is no higher than the one in force here when the repair ran.
    """
    stem = _throttle_stem_for(ctx, ref)
    if THROTTLE_NAME.fullmatch(stem) is None:  # nothing but a name ccs makes becomes a path
        msg = f"{ref!r} is not a sender ccs knows"
        raise CcError(msg)
    directory = _throttle_dir(ctx)
    path = directory / f"{stem}.jsonl"
    with keepalive.crew_events_lock(ctx.paths):
        if directory.is_symlink():
            msg = f"{directory} is a link, not a folder ccs made; not repairing anything in it"
            raise SourceUnreadableError(msg)
        try:
            content = _read_regular(path)
        except FileNotFoundError:
            return ThrottleRepair(path, "missing")
        except OSError as error:
            msg = (
                f"cannot read the send limit file {path}: {error}. It is not damaged (or not a "
                "plain file), so it is not repaired; fix its permissions or what is in its place."
            )
            raise SourceUnreadableError(msg) from error
        try:
            _throttle_parse(content)
        except ValueError:
            pass
        else:
            return ThrottleRepair(path, "healthy")
        try:
            copy = _quarantine_copy(path, content)
        except OSError as error:
            msg = f"cannot keep a copy of {path}: {error}; the file was not changed"
            raise CcError(msg) from error
        now = datetime.now(tz=UTC).isoformat()
        cooldown: list[dict[str, object]] = [
            {"id": f"repair-{uuid4()}", "at": now, "to": None, "body": None, "cooldown": True}
            for _ in range(max(1, ctx.config.crew.max_sends_per_minute))
        ]
        _throttle_replace(path, cooldown)
        return ThrottleRepair(path, "repaired", copy)


def damaged_throttles(ctx: core.Context) -> list[tuple[str, str]]:
    """Read-only: each throttle file that does not parse, with what is wrong (escaped for display).

    A file that cannot be read at all is not corruption: it is reported, and repair refuses it. So
    is a folder that cannot be listed; a folder that does not exist is simply clean. A repair
    command is printed only for a file whose name ccs made.
    """
    directory = _throttle_dir(ctx)
    try:
        with os.scandir(directory) as entries:
            names = sorted(e.name for e in entries if e.name.endswith(".jsonl"))
    except FileNotFoundError:
        return []
    except OSError as error:
        return [
            (_plain(str(directory)), _plain(f"cannot be listed ({error}); fix its permissions"))
        ]
    found: list[tuple[str, str]] = []
    for name in names:
        path = directory / name
        ours = THROTTLE_NAME.fullmatch(name.removesuffix(".jsonl")) is not None
        try:
            _throttle_parse(_read_regular(path))
        except ValueError as error:
            fix = (
                f"the owner repairs it with `ccs crew repair {path.stem}`"
                if ours
                else "its name is not one ccs makes, so ccs will not repair it"
            )
            found.append((_plain(str(path)), _plain(f"damaged ({error}); {fix}")))
        except OSError as error:
            found.append(
                (_plain(str(path)), _plain(f"unreadable ({error}); not damaged, so fix what it is"))
            )
    return found


def _throttle_record(
    ctx: core.Context, sender: str, message: dict[str, object], *, refused: bool = False
) -> None:
    """Remember an accepted send (or mark it refused) for the sender's throttle, under the lock."""
    rows = _throttle_recent(ctx, sender)
    if refused:
        kept: list[dict[str, object]] = [
            {k: v for k, v in r.items() if k != "refused"} for r in rows
        ]
        kept.extend({"release": str(r["id"])} for r in rows if r["refused"])
        kept.append({"release": str(message["id"])})
    else:
        kept = [{k: v for k, v in r.items() if k != "refused"} for r in rows]
        kept.extend({"release": str(r["id"])} for r in rows if r["refused"])
        row: dict[str, object] = {
            "id": str(message["id"]),
            "at": message["at"],
            "to": message.get("to"),
            "body": message.get("body"),
        }
        if message.get("room"):
            # A room send is one row however many members it reaches; the room and its message id
            # let a repeat of the same text be recognised without reading any room history.
            row["room"] = message["room"]
            row["room_msg_id"] = message.get("room_msg_id") or message["id"]
        kept.append(row)
    _throttle_write(ctx, sender, kept)


def record_send_locked(ctx: core.Context, message: dict[str, object]) -> None:
    """Reserve a send's throttle slot while holding the events lock, before it becomes durable."""
    _throttle_record(ctx, str(message["from"]), message)


def _mailbox_has(ctx: core.Context, uuid: str, key: str) -> bool:
    """Is message `key` in the recipient's mailbox? Unreadable counts as present (keep the slot)."""
    try:
        return any(r.get("id") == key and r.get("kind") == "message" for r in _read(ctx, uuid))
    except CcError:
        return True


def release_send_locked(ctx: core.Context, message: dict[str, object]) -> None:
    """Give back a reservation whose message was never made durable, ignoring a failed release."""
    with suppress(CcError):
        _throttle_record(ctx, str(message["from"]), message, refused=True)


def check_sender_limits_locked(ctx: core.Context, uuid: str, message: dict[str, object]) -> None:
    """Check sender limits while holding the events lock."""
    sender = str(message["from"])
    recent = _throttle_recent(ctx, sender)
    duplicate = any(
        old.get("to") == uuid and old.get("body") == message["body"] and not old.get("refused")
        for old in recent
    )
    counted = [old for old in recent if not old.get("refused")]
    cooling = any(old.get("cooldown") is True for old in counted)
    if duplicate or cooling or len(counted) >= ctx.config.crew.max_sends_per_minute:
        detail = (
            "duplicate message within 60 seconds"
            if duplicate
            else "send limit was repaired; the sender waits a full minute"
            if cooling
            else "[crew] max_sends_per_minute"
        )
        msg = f"{detail}; wait before retrying"
        raise CcError(msg)


def _store(
    ctx: core.Context,
    records: dict[str, sessions.Record],
    uuid: str,
    message: dict[str, object],
    who: identity.Caller | None = None,
) -> str:
    key = str(message["id"])
    with keepalive.crew_events_lock(ctx.paths):
        if (
            who is not None
            and who.uuid
            and not lineage.in_lineage(records, who.uuid, uuid)
            and not access.allowed_locked(ctx, records, who, uuid, "send")
        ):
            msg = "outside your lineage; use the access-request tool crew_request_access"
            raise CcError(msg)
        try:
            check_sender_limits_locked(ctx, uuid, message)
        except SourceUnreadableError:
            raise
        except CcError as error:
            detail = str(error).removesuffix("; wait before retrying")
            message["rejection"] = detail
            _write(ctx, uuid, message)
            _status(ctx, uuid, key, "failed", detail)
            raise
        # Reserve the sender's throttle slot first: a crash or failure after the message is
        # durable can then never leave recoverable mail the throttle has not counted. A reservation
        # with no message (a crash in between) only over-counts, which is the safe side.
        _throttle_record(ctx, str(message["from"]), message)
        try:
            _write(ctx, uuid, message)
        except Exception:
            # Give the slot back only when we can see nothing became durable; if the record was
            # appended and a later step (the audit) failed, or we cannot tell, keep it.
            if not _mailbox_has(ctx, uuid, key):
                release_send_locked(ctx, message)
            raise
        try:
            _status(ctx, uuid, key, "stored")
        except (CcError, OSError) as error:
            if not any(
                record.get("id") == key and record.get("status") == "stored"
                for record in _read(ctx, uuid)
            ):
                msg = (
                    f"message {key} stored status could not be written: {error}; "
                    "inspect mailbox before retrying"
                )
                raise CcError(msg) from error
            return f"stored status persistence failed: {error}; inspect before retrying"
    return ""


RESUME_SCOPE = "only descendants may be resumed; use on_stopped=queue"


def _check_resume_scope(records: dict[str, sessions.Record], sender: str, uuid: str) -> None:
    """Refuse unless `sender` (a session uuid, or the CLI owner) may resume `uuid`."""
    if sender != "cli" and uuid not in lineage.descendants_of(records, sender):
        raise CcError(RESUME_SCOPE)


def _resume(ctx: core.Context, uuid: str, sender: str) -> None:
    # The scope is re-checked under the crew lifecycle lock, in the same hold as the launch, so
    # the crew cannot change between them:
    # https://github.com/Richard-Lynch/agent-sessions/issues/133
    def authorize() -> None:
        _check_resume_scope(sessions.read(ctx.paths), sender, uuid)

    core.crew_send_resume(ctx, uuid, sender, authorize)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        current = next(
            (s for s in core.read_sessions(ctx, include_all=True) if s.session_id == uuid), None
        )
        if current and current.state is State.IDLE:
            return
        time.sleep(1)
    msg = "recipient did not become idle within 120 seconds"
    raise CcError(msg)


def _finish_delivery(
    ctx: core.Context, uuid: str, message: dict[str, object], on_stopped: str, *, stopped: bool
) -> tuple[str, str]:
    key = str(message["id"])
    refused = stopped and on_stopped == "refuse"
    typed = False  # `_deliver` writes its own intent line: its outcome is always written
    if refused:
        status, detail = "failed", "recipient stopped"
    elif stopped and on_stopped == "queue":
        status, detail = "pending", "recipient stopped"
    elif stopped:
        try:
            _resume(ctx, uuid, str(message.get("from") or ""))
        except StartUnknownError as error:  # not a failure: stays pending, nothing is started
            status, detail = "pending", f"{NOT_TYPED}could not be confirmed: {error}"
        except CcError as error:
            status, detail = "pending", f"{NOT_TYPED}{error}"
        else:
            status, detail = _deliver(ctx, uuid, message)
            typed = True
    else:
        status, detail = _deliver(ctx, uuid, message)
        typed = True
    if (
        not typed
        and not refused
        and (status, detail) == (message.get("delivery_status"), message.get("detail"))
    ):
        return status, detail  # nothing new to say: the mailbox already ends with it
    try:
        with keepalive.crew_events_lock(ctx.paths):
            if refused:
                _write(
                    ctx,
                    uuid,
                    {
                        "kind": "status",
                        "id": key,
                        "at": _now(),
                        "status": status,
                        "detail": detail,
                        "reason": REASON_RECIPIENT_STOPPED,
                    },
                )
                # Release the slot only once the terminal refusal is durable, so a failed or
                # interrupted write leaves the recoverable mail counted.
                _throttle_record(ctx, str(message["from"]), message, refused=True)
            else:
                _status(ctx, uuid, key, status, detail)
    except (CcError, OSError) as error:
        return (
            "stored",
            (
                f"delivery outcome {status} ({detail}); status persistence failed: {error}; "
                "inspect before retrying"
            ),
        )
    return status, detail


def _safe_finish_delivery(
    ctx: core.Context, uuid: str, message: dict[str, object], on_stopped: str, *, stopped: bool
) -> tuple[str, str]:
    try:
        return _finish_delivery(ctx, uuid, message, on_stopped, stopped=stopped)
    except (CcError, OSError) as error:
        return "stored", f"delivery failed: {error}; inspect before retrying"


def send(
    ctx: core.Context,
    who: identity.Caller | Callable[[], identity.Caller],
    to: str,
    text: str,
    on_stopped: Literal["refuse", "resume", "queue"] = "refuse",
    reply_to: str = "",
) -> dict[str, object]:
    try:
        if callable(who):
            who = who()
        if to.startswith("room:"):
            return _send_room(ctx, who, to[5:], text, reply_to)
        return _send(ctx, who, to, text, on_stopped, reply_to)
    except CcError as error:
        audit_refusal(ctx, None if callable(who) else who, to, str(error))
        raise


def audit_refusal(ctx: core.Context, who: identity.Caller | None, to: str, detail: str) -> None:
    """Record a refused request without touching the target mailbox."""
    with keepalive.crew_events_lock(ctx.paths):
        try:
            _audit(
                ctx,
                {
                    "kind": "failure",
                    "at": _now(),
                    "from": core.caller_label(who),
                    "to": to,
                    "detail": detail,
                },
            )
        except OSError as error:
            msg = f"cannot write crew audit: {error}; repair permissions and retry"
            raise CcError(msg) from error


def _stopped(ctx: core.Context, target: core.Session | None) -> bool:
    """Whether the recipient has ended. One still starting has not: its mail waits for it."""
    if target is None:
        return True
    state = core.settled_state(ctx, target, sessions.read(ctx.paths))
    return state in (State.STOPPED, State.DEAD, State.FAILED)


def _store_and_deliver(
    ctx: core.Context,
    uuid: str,
    message: dict[str, object],
    on_stopped: str,
    target: core.Session | None,
    who: identity.Caller,
) -> tuple[str, str, bool]:
    store_error = _store(ctx, sessions.read(ctx.paths), uuid, message, who)
    if store_error:
        return "stored", store_error, False
    stopped = _stopped(ctx, target)
    status, detail = _safe_finish_delivery(ctx, uuid, message, on_stopped, stopped=stopped)
    return status, detail, stopped


def _send(
    ctx: core.Context,
    who: identity.Caller,
    to: str,
    text: str,
    on_stopped: Literal["refuse", "resume", "queue"],
    reply_to: str,
) -> dict[str, object]:
    if len(text.encode()) > 32 * 1024:
        msg = "message exceeds 32 KiB; shorten it"
        raise CcError(msg)
    if on_stopped not in ("refuse", "resume", "queue"):
        msg = "invalid on_stopped; choose refuse, resume or queue"
        raise CcError(msg)
    records = sessions.read(ctx.paths)
    targets = _targets(ctx, records, who, to)
    live = core.read_sessions(ctx, include_all=True)
    rows, _, _ = registry.by_conversation(live)
    by_id = {s.session_id: s for s in rows if s.session_id}
    if to == "team":
        targets = [key for key in targets if key in by_id and by_id[key].live]
    results: list[dict[str, object]] = []
    prefix = str(uuid4())[:8]
    for uuid in targets:
        if on_stopped == "resume" and who.uuid:
            _check_resume_scope(records, who.uuid, uuid)
        key = prefix + str(uuid4())[8:] if to == "team" else str(uuid4())
        message: dict[str, object] = {
            "kind": "message",
            "id": key,
            "at": _now(),
            "from": core.caller_label(who),
            "from_name": records[who.uuid].name if who.uuid else core.caller_label(who),
            "to": uuid,
            "room": None,
            "body": text,
            "reply_to": reply_to or None,
            "on_stopped": on_stopped,
        }
        try:
            with keepalive.crew_delivery_lock(ctx.paths, uuid):
                status, detail, stopped = _store_and_deliver(
                    ctx, uuid, message, on_stopped, by_id.get(uuid), who
                )
        except CcError as error:
            if to != "team":
                raise
            audit_refusal(ctx, who, uuid, str(error))
            results.append({"id": key, "to": uuid, "status": "failed", "detail": str(error)})
            continue
        if stopped and on_stopped == "refuse" and status == "failed":
            msg = (
                f'{records[uuid].name or uuid} is stopped. Retry with on_stopped="resume" '
                'to resume it and deliver, or "queue" to deliver at its next start'
            )
            if to != "team":
                raise CcError(msg)
            detail = msg
        results.append({"id": key, "to": uuid, "status": status, "detail": detail})
    return {"results": results} if to == "team" else results[0]


def _check_room_throttle(ctx: core.Context, who: identity.Caller, name: str, text: str) -> None:
    sender = who.uuid or ""
    recent = _throttle_recent(ctx, sender)
    counted = [old for old in recent if not old.get("refused")]
    if (
        len(counted) >= ctx.config.crew.max_sends_per_minute
        or any(old.get("cooldown") is True for old in counted)
    ) or any(
        old.get("room") == name and old.get("body") == text and not old.get("refused")
        for old in recent
    ):
        msg = "room send throttled; wait before retrying"
        raise CcError(msg)


def _room_history_has(ctx: core.Context, name: str, room_msg_id: str) -> bool:
    """Is the room send in its log? Unreadable counts as present (keep the slot)."""
    try:
        return any(m.get("room_msg_id") == room_msg_id for m in rooms.history(ctx, name))
    except CcError:
        return True


def _reserve_and_log_room_send(ctx: core.Context, name: str, base: dict[str, object]) -> None:
    """Reserve the sender's throttle slot, then log the room send and complete its plan.

    The slot comes first, as for a direct send: a crash after the room log is written can then
    never leave a send the throttle has not counted. A reservation with no log entry (a crash in
    between) only over-counts, which is the safe side.
    """
    _throttle_record(ctx, str(base["from"]), base)
    try:
        _append(rooms.path(ctx, name).with_suffix(".jsonl"), base)
    except OSError as error:
        # Give the slot back only when the log visibly lacks the entry; unreadable keeps it.
        if not _room_history_has(ctx, name, str(base["id"])):
            release_send_locked(ctx, base)
        msg = f"cannot write room mail: {error}; inspect room before retrying"
        raise CcError(msg) from error
    try:
        _reconcile_rooms(ctx, name)
    except OSError as error:
        msg = f"cannot write room mail: {error}; inspect room before retrying"
        raise CcError(msg) from error


def _send_room(
    ctx: core.Context, who: identity.Caller, name: str, text: str, reply_to: str
) -> dict[str, object]:
    if len(text.encode()) > 32 * 1024:
        msg = "message exceeds 32 KiB; shorten it"
        raise CcError(msg)
    records = rooms.require_session(ctx, who)
    if who.uuid is None:
        msg = "room membership requires a managed session caller"
        raise CcError(msg)
    rows, _, _ = registry.by_conversation(core.read_sessions(ctx, include_all=True))
    by_id = {s.session_id: s for s in rows if s.session_id}
    room_id = str(uuid4())
    now = _now()
    with keepalive.crew_events_lock(ctx.paths):
        _reconcile_rooms(ctx, name)
        data = rooms.read(ctx, name)
        if data is None:
            msg = "room does not exist; join it first"
            raise CcError(msg)
        entries = rooms.members(data)
        if not any(m["uuid"] == who.uuid for m in entries):
            msg = "sender is not a room member; join it first"
            raise CcError(msg)
        targets = [m["uuid"] for m in entries if m["uuid"] != who.uuid]
        if any(target not in records or records[target].conflict for target in targets):
            msg = "room member is not managed or has conflicting accounts; repair membership"
            raise CcError(msg)
        _check_room_throttle(ctx, who, name, text)
        history = rooms.history(ctx, name)
        del history
        base: dict[str, object] = {
            "kind": "message",
            "id": room_id,
            "room_msg_id": room_id,
            "at": now,
            "from": who.uuid,
            "from_name": records[who.uuid].name,
            "room": name,
            "body": text,
            "reply_to": reply_to or None,
            "on_stopped": "queue",
            "recipients": {target: str(uuid4()) for target in targets},
        }
        _reserve_and_log_room_send(ctx, name, base)
    results = []
    for target in targets:
        row = by_id.get(target)
        stopped = _stopped(ctx, row)
        with keepalive.crew_delivery_lock(ctx.paths, target):
            message = next(m for m in _messages(ctx, target) if m.get("room_msg_id") == room_id)
            status = str(message.get("delivery_status") or "stored")
            detail = str(message.get("detail") or "")
            if status == "stored" and not message.get("read") and not message.get("attempt_at"):
                status, detail = _safe_finish_delivery(
                    ctx, target, message, "queue", stopped=stopped
                )
        results.append({"id": message["id"], "to": target, "status": status, "detail": detail})
    return {"room_msg_id": room_id, "results": results}


def inbox(
    ctx: core.Context,
    uuid: str,
    *,
    unread_only: bool = True,
    limit: int = 20,
    message_id: str = "",
    mark_read: bool = True,
    **filters: str,
) -> dict[str, object]:
    with keepalive.crew_delivery_lock(ctx.paths, uuid), keepalive.crew_events_lock(ctx.paths):
        _reconcile(ctx, uuid)
        messages = _messages(ctx, uuid)
        selected = [
            m
            for m in messages
            if (not unread_only or not m.get("read"))
            and (not message_id or str(m["id"]).startswith(message_id))
            and (not filters.get("room") or m.get("room") == filters["room"])
        ]
        selected = selected[-max(0, limit) :] if limit > 0 else []
        if mark_read:
            for message in selected:
                _status(ctx, uuid, str(message["id"]), "read")
        return {"messages": selected}


def retry(ctx: core.Context, now: float) -> None:
    """One pass over every conversation's mail; the audit log is read once (see `auditlog`)."""
    with auditlog.scope(ctx):
        _retry(ctx, now)


def _has_mail(ctx: core.Context, uuid: str) -> bool:
    """Whether the conversation has any mail; one without has nothing to check or deliver.

    An unreadable listing or a bad uuid counts as mail, so the full check reports it.
    """
    try:
        return _path(ctx, uuid).stat().st_size > 0
    except FileNotFoundError:
        return False
    except (OSError, CcError):
        return True


def _retry(ctx: core.Context, now: float) -> None:
    records = sessions.read(ctx.paths)
    errors: list[str] = []
    try:
        access.reconcile_notices(ctx)
    except (CcError, OSError) as error:
        errors.append(f"access notice recovery: {error}")
    try:
        with keepalive.crew_events_lock(ctx.paths):
            _reconcile_rooms(ctx)
    except (CcError, OSError) as error:
        errors.append(f"room recovery: {error}")
    rows, _, _ = registry.by_conversation(core.read_sessions(ctx, include_all=True))
    current = {s.session_id: s for s in rows if s.session_id}
    attachments = Attachments(ctx)
    for uuid in records:
        if not _has_mail(ctx, uuid):
            continue
        try:
            with keepalive.crew_delivery_lock(ctx.paths, uuid, wait=0):
                with keepalive.crew_events_lock(ctx.paths):
                    mail = _read(ctx, uuid)
                    _reconcile_records(ctx, uuid, mail)
                    pending = [
                        m
                        for m in _fold(mail)
                        if not m.get("read")
                        and m.get("delivery_status") in (None, "stored", "pending")
                    ]
                _retry_recipient(
                    ctx,
                    uuid,
                    pending,
                    current,
                    now,
                    Waits(_refusals(mail), attachments),
                )
        except CcError as error:
            errors.append(f"{uuid}: {error}")
    if errors:
        raise SourceUnreadableError("; ".join(errors))


def _refusals(records: list[dict[str, object]]) -> dict[str, tuple[str, int, str]]:
    """Per message still being refused: how many times in a row the gate gave the same refusal.

    The count and the time of the last one; any other status for the message ends the run (the
    intent line before each try does not).
    """
    runs: dict[str, tuple[str, int, str]] = {}
    for record in records:
        key = str(record["id"])
        if record["kind"] != "status":
            continue
        detail = str(record.get("detail") or "")
        if detail.startswith("gate refused: "):
            seen = runs.get(key)
            count = seen[1] + 1 if seen and seen[0] == detail else 1
            runs[key] = (detail, count, str(record["at"]))
        elif detail != "delivery attempt started":
            runs.pop(key, None)
    return runs


# What the gate says when it needs someone to act: a longer wait does no harm.
def _needs_action(detail: str) -> bool:
    return any(w in detail for w in (core.GATE_KEEPALIVE, core.GATE_INPUT_TEXT, core.GATE_COPIED))


def _is_attached(detail: str) -> bool:
    return core.GATE_ATTACHED in detail


class Attachments:
    """Whether a terminal is attached to a recipient, from one reading per pass.

    The gate's own test (`ps` for a background session, tmux's client list for a pane), read the
    first time it is asked and not at all when nothing is backing off for it. A reading that
    fails says "cannot tell" for the rest of the pass. The gate still decides at the moment of
    sending, so a reading that has gone stale costs a try at most.
    """

    def __init__(self, ctx: core.Context) -> None:
        self.ctx = ctx
        self.ps: dict[str, list[int]] | None = None
        self.tmux: dict[str, tuple[object, ...]] | None = None
        self.failed: set[str] = set()
        self.reads = 0

    @property
    def shared(self) -> bool:
        """Whether the gate sends into an attached terminal's view: nothing to wait for then."""
        return self.ctx.config.send.while_attached

    def _ps(self) -> dict[str, list[int]] | None:
        if self.ps is None and "ps" not in self.failed:
            self.reads += 1
            try:
                lines = process_tree.command_lines()
                try:
                    table: process_tree.ProcessTable | None = process_tree.read_process_table()
                except SourceUnreadableError:
                    table = None
                self.ps = process_tree.attach_clients(lines, attach_pty.helper_pids(table))
            except (CcError, OSError):
                self.failed.add("ps")
        return self.ps

    def _tmux(self) -> dict[str, tuple[object, ...]] | None:
        if self.tmux is None and "tmux" not in self.failed:
            self.reads += 1
            try:
                self.tmux = dict(core.agents_server(self.ctx).clients())
            except (CcError, OSError):
                self.failed.add("tmux")
        return self.tmux

    def attached(self, session: core.Session) -> bool | None:
        """True or False; None when it cannot be told."""
        if session.background:
            found = self._ps()
            return None if found is None else bool(registry.clients_of(session, found))
        clients = self._tmux()
        if clients is None:
            return None
        return bool(clients.get(tmux.session_name(session.session_id), ()))


@dataclass(frozen=True)
class Waits:
    """What `_retry_recipient` needs to space out a refused message's tries."""

    refusals: dict[str, tuple[str, int, str]]
    attachments: Attachments


def _refusal_wait(detail: str, count: int) -> float:
    """Seconds to leave a message that was refused `count` times the same way."""
    cap = REFUSAL_BACKOFF_MAX if _needs_action(detail) else REFUSAL_CLEARS_MAX
    if _is_attached(detail):
        cap = REFUSAL_BACKOFF_MAX  # only reached when the reading cannot say
    return min(REFUSAL_BACKOFF_BASE * 2 ** (count - 1), cap)


def _backing_off(
    refusal: tuple[str, int, str] | None,
    now: float,
    session: core.Session | None = None,
    attachments: Attachments | None = None,
) -> bool:
    """Whether the gate refused a message the same way recently enough to wait before asking.

    A refusal because a terminal is attached waits only while one still is (a cheap reading, no
    write); one that clears by itself waits at most a minute; one that needs someone to act, five.
    """
    if refusal is None:
        return False
    detail, count, at = refusal
    if count < REFUSAL_FREE_TRIES:
        return False
    if attachments is not None and session is not None and _is_attached(detail):
        if attachments.shared:
            return False  # `[send] while_attached` was turned on: the gate delivers now
        attached = attachments.attached(session)
        if attached is not None:
            return attached
    try:
        refused = datetime.fromisoformat(at).timestamp()
    except ValueError:
        return False
    # A refusal dated later than now means the clock was set back: nothing to count from.
    return refused <= now < refused + _refusal_wait(detail, count)


def _retry_needed(ctx: core.Context, uuid: str, message: dict[str, object]) -> bool:
    if message.get("read") or message.get("delivery_status") in ("delivered", "failed"):
        return False
    if not message.get("attempt_at"):
        return True
    _settle(ctx, uuid, message)
    return False


def _settle(ctx: core.Context, uuid: str, message: dict[str, object]) -> bool:
    """Mark a pasted message delivered when its notice is in the transcript by now."""
    if not message.get("attempt_at") or not _observed(ctx, uuid, message):
        return False
    with keepalive.crew_events_lock(ctx.paths):
        _status(ctx, uuid, str(message["id"]), "delivered", "observed in transcript")
    return True


def _retry_recipient(
    ctx: core.Context,
    uuid: str,
    pending: list[dict[str, object]],
    current: dict[str, core.Session],
    now: float,
    waits: Waits | None = None,
) -> None:
    waits = waits or Waits({}, Attachments(ctx))
    count = 0
    for message in pending:
        try:
            expired = now - datetime.fromisoformat(str(message["at"])).timestamp() >= EXPIRY_SECONDS
        except ValueError as error:
            msg = "cannot read crew mailbox timestamp"
            raise SourceUnreadableError(msg) from error
        if expired:
            if _settle(ctx, uuid, message):  # it landed after the last pass
                continue
            with keepalive.crew_events_lock(ctx.paths):
                _status(ctx, uuid, str(message["id"]), "failed", "expired")
            continue
        if not _retry_needed(ctx, uuid, message):
            continue
        if message.get("rejection"):
            with keepalive.crew_events_lock(ctx.paths):
                _status(ctx, uuid, str(message["id"]), "failed", str(message["rejection"]))
            continue
        if message.get("delivery_status") is None:
            with keepalive.crew_events_lock(ctx.paths):
                _status(ctx, uuid, str(message["id"]), "stored")
        target = current.get(uuid)
        if (
            target
            and target.state in (State.IDLE, State.BUSY)
            and count < RETRY_LIMIT
            and not _backing_off(
                waits.refusals.get(str(message["id"])), now, target, waits.attachments
            )
        ):
            # No wait: the next pass looks again, and one slow recipient must not hold up the rest.
            status, detail = _deliver(ctx, uuid, message, wait=0)
            count += 1
        elif _stopped(ctx, target) and (
            message.get("delivery_status") in (None, "stored")
            or (
                message.get("delivery_status") == "pending"
                and message.get("on_stopped") == "resume"
            )
        ):
            policy = str(message.get("on_stopped", "refuse"))
            _finish_delivery(ctx, uuid, message, policy, stopped=True)
            continue
        else:
            continue
        with keepalive.crew_events_lock(ctx.paths):
            _status(ctx, uuid, str(message["id"]), status, detail)


def append_record(path: Path, record: dict[str, object]) -> None:
    """Append a durable crew record while holding the events lock."""
    _append(path, record)


def queue_system_message(ctx: core.Context, uuid: str, message: dict[str, object]) -> None:
    """Queue a system notice while holding the events lock."""
    existing = next((m for m in _messages(ctx, uuid) if m["id"] == message["id"]), None)
    if existing is None:
        _write(ctx, uuid, message)
    if existing is None or not existing.get("delivery_status"):
        _status(ctx, uuid, str(message["id"]), "pending", "queued system notice")
