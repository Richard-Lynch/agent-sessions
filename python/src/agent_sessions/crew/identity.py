"""Resolve the MCP caller from the parent process and Claude's environment."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from agent_sessions import core, keepalive, registry, sessions
from agent_sessions.claude.process import ambient_env
from agent_sessions.claude.state import Session
from agent_sessions.errors import CcError, SourceUnreadableError


@dataclass(frozen=True)
class Caller:
    """Who asked. Only the CLI command builds origin "cli"; `caller()` never returns it."""

    uuid: str | None
    origin: Literal["session", "cli", "unknown"]
    via: Literal["ppid", "env"]
    session: Session | None = None


def validate_audit(content: bytes, path: str) -> None:
    msg = f"crew audit at {path} is unreadable; repair it and retry"
    if content and not content.endswith(b"\n"):
        raise CcError(msg)
    for line in content.splitlines():
        try:
            event = json.loads(line)
        except ValueError as error:
            raise CcError(msg) from error
        if not isinstance(event, dict):
            raise CcError(msg)


def append_audit_locked(ctx: core.Context, event: dict[str, object]) -> None:
    """Append a validated audit record while holding the crew events lock."""
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(os.dup(fd), "rb") as audit:
                validate_audit(audit.read(), str(path))
            data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
            if os.write(fd, data) != len(data):
                msg = "short write"
                raise OSError(msg)
        finally:
            os.close(fd)
    except OSError as error:
        msg = f"cannot write crew audit at {path}: {error}; repair its permissions and retry"
        raise CcError(msg) from error


def write_audit(ctx: core.Context, event: dict[str, object]) -> None:
    """Lock and append an audit record."""
    with keepalive.crew_events_lock(ctx.paths):
        append_audit_locked(ctx, event)


def caller(ctx: core.Context | None = None, reads: registry.Reading | None = None) -> Caller:
    found, mismatch, used = _observe(ctx, reads=reads)
    if mismatch is not None and used is not None:
        write_audit(used, mismatch)
    return found


def observe(
    ctx: core.Context | None = None, seen: list[Session] | None = None
) -> tuple[Caller, dict[str, object] | None]:
    """The caller, and the audit record a mismatch between its process and its environment needs.

    Writes nothing, so it can run where it may be abandoned; `caller` writes the record. The
    listing it read is added to `seen`, for whoever follows moved sessions with it.
    """
    found, mismatch, _ = _observe(ctx, seen)
    return found, mismatch


def _observe(
    ctx: core.Context | None,
    seen: list[Session] | None = None,
    reads: registry.Reading | None = None,
) -> tuple[Caller, dict[str, object] | None, core.Context | None]:
    env = ambient_env().get("CLAUDE_CODE_SESSION_ID")
    if env is not None:
        try:
            env = str(UUID(env))
        except ValueError as error:
            msg = "CLAUDE_CODE_SESSION_ID is not a uuid; fix the environment"
            raise CcError(msg) from error
    try:
        ctx = ctx or core.Context.load()
        listing = (
            core.read_sessions(ctx, include_all=False)
            if reads is None
            else core.read_sessions(ctx, include_all=False, reads=reads, live_only=True)
        )
        if seen is not None:
            seen.extend(listing)
        matches = [s for s in listing if s.pid == os.getppid() and s.live]
    except Exception as error:
        msg = f"cannot establish caller identity: {error}; repair the account listings and retry"
        raise CcError(msg) from error
    if len(matches) > 1:
        msg = "cannot establish caller identity: ambiguous parent process; repair listings"
        raise CcError(msg)
    observed = matches[0] if matches else None
    if observed and not observed.session_id:
        msg = (
            "cannot establish caller identity: parent process has no session UUID; repair listings"
        )
        raise CcError(msg)
    found = observed.session_id if observed else None
    mismatch: dict[str, object] | None = None
    if found and env and found != env and ctx is not None:
        mismatch = {
            "event": "identity-mismatch",
            "ppid": found,
            "env": env,
            "at": datetime.now(tz=UTC).isoformat(),
        }
    if found:
        return Caller(found, "session", "ppid", observed), mismatch, ctx
    return Caller(env, "session" if env else "unknown", "env"), mismatch, ctx


def _transcripts(projects: Path, uuid: str) -> list[Path]:
    """Find `<project>/<uuid>.jsonl`; only a missing directory counts as empty."""
    try:
        with os.scandir(projects) as entries:
            names = sorted(entry.name for entry in entries)
    except FileNotFoundError:
        return []
    except OSError as error:
        msg = f"cannot read transcripts: {error}; repair permissions"
        raise SourceUnreadableError(msg) from error
    found = []
    for name in names:
        path = projects / name / f"{uuid}.jsonl"
        try:
            path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            msg = f"cannot read transcripts: {error}; repair permissions"
            raise SourceUnreadableError(msg) from error
        found.append(path)
    return found


def transcript(ctx: core.Context, record: sessions.Record, uuid: str) -> Path | None:
    """Locate the unique transcript for a managed session account."""
    account = ctx.account(record.account)
    if record.account and account is None:
        msg = "session account is unavailable; repair account configuration"
        raise CcError(msg)
    if account:
        projects = ctx.lister(account).projects_dir
    else:  # a crew session's output is read from the owner's folder, not one a caller names
        projects = core.fixed_claude_dir(ctx, None, "reading a session's transcript") / "projects"
    paths = _transcripts(projects, uuid)
    if len(paths) > 1:
        msg = "multiple transcripts for session; resolve the duplicate"
        raise CcError(msg)
    return paths[0] if paths else None
