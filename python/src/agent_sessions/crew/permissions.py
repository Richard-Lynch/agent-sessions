"""Resolve and enforce the permission ceiling for a delegated session."""

import json
from pathlib import Path

from agent_sessions.errors import CcError

_RANK = {
    "plan": 0,
    "dontAsk": 1,
    "manual": 2,
    "acceptEdits": 3,
    "auto": 4,
    "bypassPermissions": 5,
    "danger": 5,
}


def _settings_mode(path: Path) -> str | None:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "manual"
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    permissions = data.get("permissions", {})
    if not isinstance(permissions, dict):
        return None
    mode = permissions.get("defaultMode", "manual")
    return mode if isinstance(mode, str) else None


def ceiling(saved: str | None, requested: str | None, settings: Path) -> tuple[str, str]:
    """Return the child mode and any note; reject modes above the parent's effective mode."""
    parent = _settings_mode(settings) if saved in {"", "settings"} else saved
    note = ""
    if parent not in _RANK:
        msg = "parent permission could not be determined; repair the saved options or settings"
        raise CcError(msg)
    child = parent if requested is None else requested
    if child not in _RANK:
        msg = f"{child!r} is not an explicit permission mode; choose one at or below {parent}"
        raise CcError(msg)
    if _RANK[child] > _RANK[parent]:
        msg = f"permission {child} exceeds parent mode {parent}; choose {parent} or stricter"
        raise CcError(msg)
    return child, note
