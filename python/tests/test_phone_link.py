"""https://github.com/code-is-magic/agent-sessions/issues/192: a session's own phone link, only."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sessions import core
from agent_sessions.claude import process_file
from agent_sessions.cli import app
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, ID, LINK, OTHER_LINK, SID, record
from tests.test_keepalive_flags import MISSING, PACE, Setup, keepalive_session

__all__ = ["keepalive_session"]
pytestmark = pytest.mark.usefixtures("trusted_tmp")

MINE = LINK.rsplit("/", 1)[1]  # as the process file spells it


@pytest.mark.parametrize(
    ("bridge", "link"),
    [
        (MINE, LINK),
        (MINE.replace("session", "cse"), LINK),  # as a job's state.json spells the same session
        (None, None),  # Remote Control was turned off
        ("", None),
        ("session_", None),
        (f"{MINE}/../x", None),
        (7, None),
    ],
)
def test_the_process_says_its_own_link(
    fake_claude: FakeClaude, home: Path, bridge: object, link: str | None
) -> None:
    fake_claude.process(SID, bridge)
    assert process_file.phone_link(home / ".claude", 1001, SID) == link


def test_no_link_from_a_file_that_is_missing_or_broken_or_of_another(
    fake_claude: FakeClaude, home: Path
) -> None:
    folder = home / ".claude"
    assert process_file.phone_link(folder, 1001, SID) is None
    fake_claude.process("00000000-0000-4000-8000-00000000000b", MINE)  # a dead one's pid, reused
    assert process_file.phone_link(folder, 1001, SID) is None
    for text in ("{", "[]"):
        (folder / "sessions" / "1001.json").write_text(text)
        assert process_file.phone_link(folder, 1001, SID) is None


def test_restart_prints_the_sessions_own_link(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    """The case it was found in: a launcher, whose screen shows the links of what it started."""
    keepalive_session(MISSING)
    fake_claude.logs(ID, f"Started it: {OTHER_LINK}\nThis session is at {LINK}\n")
    result = CliRunner().invoke(app, ["restart", "demo"])
    assert result.exit_code == 0, result.output
    assert f"  phone:  {LINK}\n" in result.output


def test_a_link_of_before_the_restart_is_not_reported(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    """Remote Control never connects: the old id, still on the screen, says nothing."""
    ctx = keepalive_session(MISSING)
    fake_claude.logs(ID, f"This session is at {LINK}\n")
    fake_claude.process(SID, MINE)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · demo (idle)\n", debug_lines=CONNECTED[:1])
    result = core.restart_session(ctx, "demo", pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert (result.outcome, result.link) == ("RC pending", None)


def test_a_session_with_no_process_has_no_link(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1", pid=None, status=None, state="stopped")])
    (stopped,) = core.read_sessions(ctx, include_all=False)
    assert core.phone_link(ctx, stopped) is None
