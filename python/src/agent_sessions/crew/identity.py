"""Resolve the MCP caller from the parent process and Claude's environment."""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from agent_sessions import core
from agent_sessions.claude.process import ambient_env
from agent_sessions.claude.state import Session
from agent_sessions.crew import events
from agent_sessions.errors import CcError


@dataclass(frozen=True)
class Caller:
    """Who asked. Only the CLI command builds origin "cli"; `caller()` never returns it."""

    uuid: str | None
    origin: Literal["session", "cli", "unknown"]
    via: Literal["ppid", "env"]
    session: Session | None = None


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
        matches = [
            s
            for s in core.read_sessions(ctx, include_all=False)
            if s.pid == os.getppid() and s.live
        ]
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
    if found and env and found != env and ctx is not None:
        events.append(
            ctx.paths,
            {
                "event": "identity-mismatch",
                "ppid": found,
                "env": env,
                "at": datetime.now(tz=UTC).isoformat(),
            },
        )
    if found:
        return Caller(found, "session", "ppid", observed)
    return Caller(env, "session" if env else "unknown", "env")
