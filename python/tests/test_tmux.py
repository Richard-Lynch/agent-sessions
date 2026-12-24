"""`claude/tmux.py`: the agents server's commands, their failures, and the `$TMUX` check."""

import os
import socket
from pathlib import Path

import pytest

from agent_sessions.claude import tmux
from agent_sessions.errors import SourceUnreadableError
from tests.conftest import FakeClaude


def server_in(fake: FakeClaude, name: str = "agents", timeout: float = tmux.TIMEOUT) -> tmux.Server:
    fake.tools.tmux_dir.mkdir(parents=True, exist_ok=True)
    fake.tools.tmux_dir.chmod(0o700)
    return tmux.Server(fake.tools.tmux_dir / name, timeout=timeout)


def test_names_and_targets_are_exact() -> None:
    assert tmux.session_name("00000000-0000-4000-8000-0000000000e1") == "agents-000000000000"
    assert tmux.window_of("agents-06b29a485988") == "=agents-06b29a485988:"


def test_pane_lines_that_are_not_panes_are_skipped() -> None:
    good = "%1\t4242\t1\t143\t0\tu\t120\t40\tagents-x\t1"
    panes = tmux.parse_panes(f"junk\n{good}\n%2\tnot-a-pid\t0\n")
    assert panes == (
        tmux.Pane("%1", 4242, dead=True, dead_status=143, attached=0, uuid="u", width=120,
                  height=40, session="agents-x", labelled=True),
    )  # fmt: skip


def test_a_dead_pane_without_a_pid_is_still_a_pane() -> None:
    """tmux 3.8 prints no pid for one; unseen, it blocked the next start under its name."""
    (pane,) = tmux.parse_panes("%2\t\t1\t143\t0\tu\t120\t40\tagents-x\t\n")
    assert (pane.id, pane.pid, pane.dead, pane.session) == ("%2", 0, True, "agents-x")
    assert tmux.parse_panes("%2\t\t0\t\t0\tu\t120\t40\tagents-x\t\n") == ()


def test_no_socket_is_no_server_and_a_dead_one_too(fake_claude: FakeClaude) -> None:
    server = server_in(fake_claude)
    assert not server.present
    assert server.panes() is None
    dead = server_in(fake_claude, "dead")
    fake_claude.tools.tmux_server("dead")
    assert dead.panes() is None  # "no server running": not running, never "cannot tell"


def test_a_server_that_does_not_answer_is_unreadable(fake_claude: FakeClaude) -> None:
    hung = server_in(fake_claude, "hung", timeout=0.2)
    fake_claude.tools.tmux_server("hung")
    with pytest.raises(SourceUnreadableError, match=r"did not answer in 0\.2 s"):
        hung.panes()
    broken = server_in(fake_claude, "broken")
    fake_claude.tools.tmux_server("broken")
    assert broken.panes() is None  # "error connecting": a socket nobody listens on
    agents = server_in(fake_claude)
    fake_claude.tools.tmux_server("agents")
    with pytest.raises(SourceUnreadableError, match="exited 2: fake tmux: unsupported"):
        agents.run("bogus-command")
    missing = tmux.Server(broken.socket, exe="/nonexistent/tmux")
    with pytest.raises(SourceUnreadableError, match="could not be run"):
        missing.panes()


def test_a_session_that_exists_gets_a_new_window_and_options(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CCS_FAKE_PS_REAL", "1")
    server = server_in(fake_claude)
    sleeper = ["/bin/sleep", "30"]
    try:
        first = server.start("agents-x", tmp_path, sleeper, uuid="u", account="sub2")
        second = server.start("agents-x", tmp_path, sleeper, uuid="u", account="sub2")
        assert first != second
        assert len(server.session_panes("agents-x")) == 2
        calls = (fake_claude.tools.root / "tmux_calls.txt").read_text()
        assert "new-window -t =agents-x: -c" in calls
        assert "set-option -t =agents-x: @agents_account sub2" in calls
        assert server.attach_argv("agents-x")[-3:] == ["attach-session", "-t", "=agents-x"]
        assert server.switch_argv("agents-x")[-3:] == ["switch-client", "-t", "=agents-x"]
    finally:
        for pane in server.panes() or ():
            os.kill(pane.pid, 9)


def test_inside_compares_socket_paths(fake_claude: FakeClaude, tmp_path: Path) -> None:
    server = server_in(fake_claude)
    path = server.socket
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        assert tmux.inside(None, server) is None
        assert tmux.inside(f"{tmp_path}/gone,1,0", server) is None  # a stale $TMUX
        assert tmux.inside(f"{path},1,0", server) is True
        other = fake_claude.tools.tmux_server("other")
        assert tmux.inside(f"{other},1,0", server) is False


def test_a_socket_that_is_someone_elses_is_refused(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = server_in(fake_claude)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(server.socket))
        uid = os.getuid()
        monkeypatch.setattr(tmux.os, "getuid", lambda: uid + 1)
        with pytest.raises(SourceUnreadableError, match="must be yours alone"):
            server.check_owner()


def test_the_first_start_makes_the_socket_directory_private(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CCS_FAKE_PS_REAL", "1")
    folder = tmp_path / "fresh-login" / "tmux-501"
    server = tmux.Server(folder / "agents")
    pane = server.start("agents-x", tmp_path, ["/bin/sleep", "30"], uuid="u")
    try:
        assert folder.stat().st_mode & 0o777 == 0o700
        assert pane.startswith("%")
    finally:
        for found in server.panes() or ():
            os.kill(found.pid, 9)
    del fake_claude
