"""Remote Control evidence from a session's debug file."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_sessions.claude import debug_log
from agent_sessions.claude.debug_log import (
    CONNECTED,
    HEARTBEAT_STALE,
    TORN_DOWN,
    Bridge,
    follow_rotation,
    parse_bridge,
    parse_bridge_bytes,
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


def test_every_pattern_has_a_marker_and_every_marker_belongs_to_a_pattern() -> None:
    """A pattern with no marker would never be read from a log; the table keeps them together."""
    patterns = {pattern for pattern, _ in debug_log._TABLE}
    assert patterns == {debug_log._HEARTBEAT_RE, debug_log._STATE_RE, debug_log._TEARDOWN_RE}
    for pattern, markers in debug_log._TABLE:
        assert markers
        for marker in markers:
            literal = re.escape(marker.decode()).replace("\\ ", " ")
            assert literal in pattern.pattern or marker.decode() in pattern.pattern


def test_a_complete_state_line_wins_over_a_teardown_before_it() -> None:
    complete = (
        "2026-01-02T10:00:01.000Z [remote-bridge] Torn down "
        "2026-01-02T10:00:01.000Z [bridge:repl] handleStateChange state=connected"
    )
    assert parse_bridge(complete).state == "connected"


def test_a_teardown_with_only_part_of_a_state_line_is_torn_down() -> None:
    partial = (
        "2026-01-02T10:00:01.000Z [remote-bridge] Torn down [bridge:repl] handleStateChange state="
    )
    assert parse_bridge(partial).state == TORN_DOWN


def test_a_line_with_an_impossible_time_is_skipped_not_raised() -> None:
    text = (
        "2026-99-99T99:99:99.000Z [DEBUG] CCRClient: Heartbeat sent\n"
        "2026-01-02T10:00:01Z [bridge:repl] handleStateChange state=connected\n"
        "2026-01-02T10:00:02.000Z [bridge:repl] handleStateChange state=connected\n"
    )
    bridge = parse_bridge(text)
    assert (bridge.state, bridge.heartbeat, bridge.lines) == (CONNECTED, None, 1)
    assert parse_bridge_bytes(text.encode()) == bridge
