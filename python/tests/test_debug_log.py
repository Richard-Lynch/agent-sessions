"""Remote Control evidence from a session's debug file, and the phone link in `claude logs`."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions.claude.debug_log import (
    HEARTBEAT_STALE,
    Bridge,
    follow_rotation,
    parse_bridge,
    phone_link,
    read_bridge,
)
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FIXTURES

T0 = datetime(2026, 1, 2, 10, 0, tzinfo=UTC).timestamp()


def test_connected_generation() -> None:
    bridge = parse_bridge((FIXTURES / "debug_connected.log").read_text())
    assert bridge.connected
    assert bridge.state == "connected"
    assert bridge.heartbeat == T0 + 40
    assert bridge.lines == 4
    assert bridge.rc(T0 + 41) == "ok"
    assert bridge.rc(T0 + 40 + HEARTBEAT_STALE + 1) == "down"


def test_torn_down_is_down_even_with_a_recent_heartbeat() -> None:
    bridge = parse_bridge((FIXTURES / "debug_torn_down.log").read_text())
    assert bridge.state == "torn_down"
    assert bridge.connected  # it was, in this generation
    assert bridge.rc(T0 + 21) == "down"


def test_lines_older_than_the_generation_are_ignored() -> None:
    text = (FIXTURES / "debug_connected.log").read_text()
    bridge = parse_bridge(text, since=T0 + 30)
    assert bridge.lines == 1
    assert not bridge.connected
    assert bridge.heartbeat == T0 + 40


def test_no_evidence_is_a_question_mark_and_evidence_of_no_heartbeat_is_down() -> None:
    assert Bridge(None, None, connected=False, lines=0).rc(T0) == "?"
    assert Bridge("ready", None, connected=False, lines=1).rc(T0) == "down"


def test_read_bridge(tmp_path: Path) -> None:
    assert read_bridge(tmp_path / "missing.log") is None
    (tmp_path / "x.log").write_text((FIXTURES / "debug_connected.log").read_text())
    read = read_bridge(tmp_path / "x.log")
    assert read is not None
    assert read.connected
    with pytest.raises(SourceUnreadableError, match="cannot read"):
        read_bridge(tmp_path)  # a directory


def test_phone_link() -> None:
    text = (FIXTURES / "logs_with_link.txt").read_text()
    assert phone_link(text) == "https://claude.ai/code/session_0000000000000000"
    assert phone_link("idle — send a prompt to start") is None


def test_follow_rotation_puts_the_live_file_back_under_the_id(tmp_path: Path) -> None:
    # What claude's 10 MB rotation leaves: the pending symlink renamed to .1, a fresh regular file.
    (tmp_path / "abcd1234.debug.log").write_text("old\n")
    (tmp_path / "pending-1.debug.log.1").symlink_to("abcd1234.debug.log")
    (tmp_path / "pending-1.debug.log").write_text("live\n")
    (tmp_path / "pending-2.debug.log").symlink_to("other.debug.log")  # untouched: not rotated
    assert follow_rotation(tmp_path) == ["abcd1234.debug.log"]
    assert (tmp_path / "abcd1234.debug.log").read_text() == "live\n"
    assert (tmp_path / "abcd1234.debug.log.1").read_text() == "old\n"
    assert (tmp_path / "pending-1.debug.log").resolve() == (tmp_path / "abcd1234.debug.log")
    assert not (tmp_path / "pending-1.debug.log.1").is_symlink()
    assert (tmp_path / "pending-2.debug.log").is_symlink()
    assert follow_rotation(tmp_path) == []  # settled: nothing left to do


def test_follow_rotation_skips_a_rotation_not_yet_replaced(tmp_path: Path) -> None:
    (tmp_path / "abcd1234.debug.log").write_text("old\n")
    (tmp_path / "pending-1.debug.log.1").symlink_to("abcd1234.debug.log")
    assert follow_rotation(tmp_path) == []  # claude has not opened the new file yet
    assert (tmp_path / "abcd1234.debug.log").read_text() == "old\n"


def test_follow_rotation_in_an_unwritable_dir_does_nothing(tmp_path: Path) -> None:
    (tmp_path / "pending-1.debug.log.1").symlink_to("abcd1234.debug.log")
    tmp_path.chmod(0o500)
    try:
        assert follow_rotation(tmp_path) == []
    finally:
        tmp_path.chmod(0o700)
