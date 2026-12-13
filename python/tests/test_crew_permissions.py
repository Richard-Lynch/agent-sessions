"""The permission ceiling is independent of launcher defaults."""

from pathlib import Path

import pytest

from agent_sessions.crew.permissions import ceiling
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
    mode, note = ceiling("settings", None, path)
    assert mode == "manual"
    assert "could not be determined" in note
    with pytest.raises(CcError, match="parent mode manual"):
        ceiling(None, "auto", path)
