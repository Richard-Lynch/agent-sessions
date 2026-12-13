"""Resolve the MCP caller from the parent process and Claude's environment."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from agent_sessions import core, keepalive
from agent_sessions.claude.process import ambient_env
from agent_sessions.errors import CcError, ClaudeFailedError, SourceUnreadableError


@dataclass(frozen=True)
class Caller:
    uuid: str | None
    origin: Literal["session", "cli"]
    via: Literal["ppid", "env"]


def _validate_audit(content: bytes, path: str) -> None:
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


def caller(ctx: core.Context | None = None) -> Caller:
    env = ambient_env().get("CLAUDE_CODE_SESSION_ID")
    if env is not None:
        try:
            env = str(UUID(env))
        except ValueError as error:
            msg = "CLAUDE_CODE_SESSION_ID is not a uuid; fix the environment"
            raise CcError(msg) from error
    try:
        ctx = ctx or core.Context.load()
        found = next(
            (
                s.session_id
                for s in core.read_sessions(ctx, include_all=False)
                if s.pid == os.getppid() and s.session_id
            ),
            None,
        )
    except (ClaudeFailedError, SourceUnreadableError) as error:
        msg = f"cannot establish caller identity: {error}; repair the account listings and retry"
        raise CcError(msg) from error
    if found and env and found != env and ctx is not None:
        directory = ctx.paths.state_dir / "crew"
        path = directory / "events.jsonl"
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)
            with keepalive.crew_events_lock(ctx.paths):
                fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(os.dup(fd), "rb") as audit:
                        content = audit.read()
                    _validate_audit(content, str(path))
                    os.write(
                        fd,
                        (
                            json.dumps(
                                {
                                    "event": "identity-mismatch",
                                    "ppid": found,
                                    "env": env,
                                    "at": datetime.now(tz=UTC).isoformat(),
                                }
                            )
                            + "\n"
                        ).encode(),
                    )
                finally:
                    os.close(fd)
        except OSError as error:
            msg = f"cannot write crew audit at {path}: {error}; repair its permissions and retry"
            raise CcError(msg) from error
    if found:
        return Caller(found, "session", "ppid")
    return Caller(env, "session" if env else "cli", "env")
