"""Placing a session by process ancestry only (spec §6), and the start-time identity check."""

import sys

import pytest

from agent_sessions.claude import process_tree
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FIXTURES, FakeClaude


@pytest.fixture
def table() -> process_tree.ProcessTable:
    return process_tree.parse_ps((FIXTURES / "ps_table.txt").read_text())


def test_parse_keeps_the_base_name_and_spaces_in_comm(table: process_tree.ProcessTable) -> None:
    assert table.processes[400].comm == "Code Helper (Plugin)"
    assert table.processes[300].comm == "iTerm2"
    assert table.processes[301].comm == "-zsh"
    assert 7000 in table.processes


def test_ancestors_stop_at_init_and_on_cycles(table: process_tree.ProcessTable) -> None:
    assert [p.pid for p in table.ancestors(2001)] == [401, 400, 1]
    assert table.ancestors(1) == []
    assert table.ancestors(424242) == []
    assert [p.pid for p in table.ancestors(7000)] == [7001]  # 7000 ↔ 7001: stops


def test_placement(table: process_tree.ProcessTable) -> None:
    panes = {501: "default"}
    assert table.place(2001, panes) == "VS Code (external)"
    assert table.place(2002, panes) == "tmux:default (legacy)"
    assert table.place(501, panes) == "tmux:default (legacy)"  # `exec claude`: the pane's own pid
    assert table.place(2003, panes) == "Unknown (external)"
    assert table.place(301, {}) == "iTerm (external)"
    # A pane wins over a terminal further up, and env never enters into it.
    assert table.place(2002, {}) == "Unknown (external)"


def test_read_process_table_and_command_lines(fake_claude: FakeClaude) -> None:
    del fake_claude
    live = process_tree.read_process_table()
    assert live.processes[2001].comm == "claude"
    lines = process_tree.command_lines()
    assert lines[310] == "claude daemon run --origin transient"


def test_start_time(fake_claude: FakeClaude) -> None:
    assert process_tree.start_time(2001) == "Thu  1 Jan 10:00:00 2026"
    fake_claude.tools.gone(2001)
    assert process_tree.start_time(2001) is None


def test_no_ps_is_unreadable(fake_claude: FakeClaude) -> None:
    fake_claude.tools.remove("ps")
    with pytest.raises(SourceUnreadableError, match="no `ps` on PATH"):
        process_tree.read_process_table()
    assert process_tree.start_time(1) is None


def test_a_hanging_ps_is_unreadable(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_claude.bin_dir / "ps").write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5)\n")
    monkeypatch.setattr(process_tree, "PS_TIMEOUT", 0.2)
    with pytest.raises(SourceUnreadableError, match=r"did not answer in 0\.2 s"):
        process_tree.read_process_table()


def test_an_unrunnable_ps_is_unreadable(fake_claude: FakeClaude) -> None:
    (fake_claude.bin_dir / "ps").write_text("")  # executable, nothing to run
    with pytest.raises(SourceUnreadableError, match="could not be run"):
        process_tree.read_process_table()


def test_a_failing_ps_is_unreadable(fake_claude: FakeClaude) -> None:
    (fake_claude.bin_dir / "ps").write_text("#!/bin/sh\necho nope >&2\nexit 3\n")
    with pytest.raises(SourceUnreadableError, match="exited 3: nope"):
        process_tree.command_lines()
