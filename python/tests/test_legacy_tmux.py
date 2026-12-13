"""Legacy tmux servers: every socket read once, 2 s each, `cannot read` as its own state."""

import time
from pathlib import Path

import pytest

from agent_sessions.claude import legacy_tmux
from tests.conftest import FIXTURES, FakeClaude


def test_parse_panes_skips_lines_that_are_not_panes() -> None:
    panes = legacy_tmux.parse_panes("default", (FIXTURES / "tmux_default.txt").read_text())
    assert [p.pid for p in panes] == [501, 999]
    assert panes[0] == legacy_tmux.Pane("default", 501, "deck", "0.0", "/home/user/app-any-deck")


def test_every_socket_is_read_and_each_has_its_own_state(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = fake_claude.tools
    tools.tmux_server("default", (FIXTURES / "tmux_default.txt").read_text())
    tools.tmux_server("dead")
    tools.tmux_server("broken")
    tools.tmux_server("hung")
    (tools.tmux_dir / "not-a-socket").write_text("")
    monkeypatch.setattr(legacy_tmux, "TMUX_TIMEOUT", 5.0)  # a loaded runner; the fake hangs 10 s
    started = time.monotonic()
    reads = {r.server: r for r in legacy_tmux.read_servers(tools.tmux_dir)}
    assert time.monotonic() - started < 9.5  # the hung server costs its timeout, not more
    assert set(reads) == {"default", "dead", "broken", "hung"}
    assert reads["default"].ok
    assert [p.pid for p in reads["default"].panes] == [501, 999]
    assert reads["dead"].status == legacy_tmux.NOT_PRESENT
    assert reads["broken"].status == "cannot read: tmux exited 2: error connecting"
    assert reads["hung"].status == "cannot read: server did not answer in 5 s"
    assert legacy_tmux.pane_pids(list(reads.values())) == {501: "default", 999: "default"}


def test_no_directory_means_no_servers(tmp_path: Path) -> None:
    assert legacy_tmux.read_servers(tmp_path / "missing") == []


def test_no_tmux_binary(fake_claude: FakeClaude) -> None:
    fake_claude.tools.tmux_server("default")
    fake_claude.tools.remove("tmux")
    [read] = legacy_tmux.read_servers(fake_claude.tools.tmux_dir)
    assert read.status == "cannot read: no `tmux` on PATH"
    assert not read.ok


def test_unrunnable_tmux(fake_claude: FakeClaude) -> None:
    fake_claude.tools.tmux_server("default")
    (fake_claude.bin_dir / "tmux").write_text("")  # executable bit set, nothing to run
    [read] = legacy_tmux.read_servers(fake_claude.tools.tmux_dir)
    assert read.status.startswith("cannot read: ")


def test_socket_dir_is_per_uid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    assert legacy_tmux.socket_dir(501) == tmp_path / "tmux-501"
    monkeypatch.delenv("TMUX_TMPDIR")
    assert legacy_tmux.socket_dir().name.startswith("tmux-")
    assert legacy_tmux.socket_dir(501).parent.name == "tmp"
