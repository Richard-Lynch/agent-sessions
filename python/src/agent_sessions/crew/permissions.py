"""Resolve and enforce the permission ceiling for a delegated session."""

import json
import re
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


def approval_allowed(mode: str | None, tool: str, settings: Path) -> bool:
    """Return whether a parent may approve a tool under its account ceiling.

    Malformed account settings are an error rather than an empty deny list. Rules with
    tool arguments still name that tool; treating them as a blanket denial is conservative.
    """
    try:
        data: object = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as error:
        msg = "account permissions are unreadable; repair settings before approving"
        raise CcError(msg) from error
    if not isinstance(data, dict) or not isinstance(data.get("permissions", {}), dict):
        msg = "account permissions are unreadable; repair settings before approving"
        raise CcError(msg)
    account_permissions = data.get("permissions", {})
    deny = account_permissions.get("deny", [])
    if not isinstance(deny, list) or not all(isinstance(rule, str) for rule in deny):
        msg = "account permissions deny rules are unreadable; repair settings before approving"
        raise CcError(msg)

    def matches(rule: str) -> bool:
        name = rule.split("(", 1)[0].strip()
        pattern = re.escape(name).replace(r"\*", ".*")
        return bool(re.fullmatch(pattern, tool)) or (
            name.startswith("mcp__") and name.count("__") == 1 and tool.startswith(name + "__")
        )

    if any(matches(rule) for rule in deny):
        return False
    if mode in {"", "settings"}:
        mode = account_permissions.get("defaultMode", "manual")
    if not isinstance(mode, str):
        return False
    if mode in {"bypassPermissions", "danger"}:
        return True
    return mode in {"acceptEdits", "auto"} and tool in {
        "Edit",
        "Write",
        "NotebookEdit",
        "Read",
        "Glob",
        "Grep",
        "LS",
    }
