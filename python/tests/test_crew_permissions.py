"""The permission ceiling is independent of launcher defaults."""

import json
from pathlib import Path

import pytest

from agent_sessions.crew.permissions import approval_allowed, ceiling
from agent_sessions.errors import CcError

MODES = ("plan", "dontAsk", "manual", "acceptEdits", "auto", "bypassPermissions", "danger")


@pytest.mark.parametrize("parent", MODES)
@pytest.mark.parametrize("child", MODES)
def test_ceiling(parent: str, child: str, tmp_path: Path) -> None:
    ranks = {mode: min(index, 5) for index, mode in enumerate(MODES)}
    if ranks[child] > ranks[parent]:
        with pytest.raises(CcError, match=f"parent mode {parent}"):
            ceiling(parent, child, tmp_path / "settings.json")
    else:
        assert ceiling(parent, child, tmp_path / "settings.json") == (child, "")


def test_settings_and_unknown(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    assert ceiling("settings", None, path) == ("manual", "")
    path.write_text('{"permissions": {"defaultMode": "plan"}}')
    assert ceiling("", None, path) == ("plan", "")
    path.write_text("invalid")
    with pytest.raises(CcError, match="could not be determined"):
        ceiling("settings", None, path)
    with pytest.raises(CcError, match="could not be determined"):
        ceiling(None, "auto", path)


def test_approval_ceiling(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    assert approval_allowed("bypassPermissions", "Bash", settings)
    assert approval_allowed("danger", "Bash", settings)
    assert approval_allowed("acceptEdits", "Edit", settings)
    assert approval_allowed("auto", "Read", settings)
    assert not approval_allowed("auto", "Bash", settings)
    assert not approval_allowed("manual", "Edit", settings)
    assert not approval_allowed(None, "Read", settings)
    settings.write_text('{"permissions": {"deny": ["Bash(rm:*)"]}}')
    assert not approval_allowed("danger", "Bash", settings)
    settings.write_text('{"permissions": {"deny": "Bash"}}')
    with pytest.raises(CcError, match="unreadable"):
        approval_allowed("danger", "Bash", settings)


@pytest.mark.parametrize("rule", ["mcp__github__*", "mcp__github", "mcp__*", "*issue"])
def test_deny_tool_patterns(tmp_path: Path, rule: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"deny": [rule]}}))
    assert not approval_allowed("danger", "mcp__github__create_issue", settings)
    assert approval_allowed("danger", "Read", settings)
