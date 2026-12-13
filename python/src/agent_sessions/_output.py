"""Shared output formatting for started sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_sessions import core


def _started(result: core.NewResult) -> dict[str, object]:
    data: dict[str, object] = {
        "id": result.session.id or None,
        "session_id": result.session.session_id,
        "name": result.session.name,
        "cwd": str(result.work_dir),
        "backend": "bg" if result.session.background else "tmux",
        "outcome": result.outcome,
        "phone_link": result.link,
        "notes": list(result.notes),
        "debug_log": str(result.debug_log),
    }
    if result.account:
        data["account"] = result.account
    return data
