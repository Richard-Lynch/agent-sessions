"""A private pty running the (fake) `claude attach`: draw, type, submit, detach."""

import os
import time
from pathlib import Path

import pytest

from agent_sessions.claude import attach_pty, process_tree, view
from agent_sessions.errors import CcError, NotTypedError
from tests.conftest import FakeClaude

ID = "0a0a0a0a"
WAIT_FOR_READS = 20_000  # a 0.4 s drain of a busy client reads about 500 times


def open_attach(fake: FakeClaude) -> attach_pty.Attachment:
    return attach_pty.Attachment.open(
        [str(fake.bin_dir / "claude"), "attach", ID], columns=120, lines=40
    )


def test_type_submit_and_detach(fake_claude: FakeClaude) -> None:
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    att = open_attach(fake_claude)
    try:
        assert att.wait_for(lambda rows: view.parse_view(rows).recognised, 10.0)
        assert view.parse_view(att.rows(), att.screen.faint()).kind == view.IDLE
        att.paste("hello\nworld")
        att.enter()
        assert att.wait_for(lambda rows: view.parse_view(rows).kind == view.BUSY, 10.0)
        assert view.contains(att.rows(), "hello world")
    finally:
        code = att.detach()
    assert code == 0
    typed = fake_claude.typed()
    assert (
        typed == attach_pty.PASTE_START + b"hello\nworld" + attach_pty.PASTE_END + b"\r" + b"\x1a"
    )
    assert not att.alive


def test_drain_stops_at_its_deadline_when_the_client_never_pauses(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that redraws without pause cannot keep the caller attached past its deadline.

    The deadline is judged by the code, not by how long a loaded machine took to run it: the test
    gives a deadline that is already past and counts the reads, so no real-time limit is involved.
    """
    (fake_claude.bin_dir / "claude").write_text("#!/bin/sh\nwhile :; do echo busy; done\n")
    att = open_attach(fake_claude)
    reads, limit = 0, 1_000
    pump = attach_pty.Attachment.pump

    def counting(self: attach_pty.Attachment, timeout: float) -> bool:
        nonlocal reads
        reads += 1
        assert reads < limit, "drain kept reading past its deadline"
        return pump(self, timeout)

    try:
        started = time.monotonic()
        while not att.received:  # the client has started drawing, however slowly
            att.pump(0.1)
            assert time.monotonic() - started < 60, "the client never drew anything"
        with monkeypatch.context() as patch:  # undoes only this patch, not the test's HOME
            patch.setattr(attach_pty.Attachment, "pump", counting)
            att.drain(quiet=30.0, deadline=time.monotonic() - 1.0)
            assert reads == 1  # the first read that brought data was the last
            reads, limit = 0, WAIT_FOR_READS  # the last drain of a timed-out wait ends by clock
            assert att.wait_for(lambda rows: "never" in rows, 0.0) is False
    finally:
        att.process.kill()  # the busy client never stops by itself: no limit on reaping it
        att.detach(timeout=30.0)


def test_the_client_gets_the_filtered_environment(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    fake_claude.screen(ID, "real_idle")
    att = open_attach(fake_claude)
    try:
        att.wait_for(lambda rows: view.parse_view(rows).recognised, 10.0)
    finally:
        att.detach()
    attach_call = next(c for c in fake_claude.calls() if c["argv"] == ["attach", ID])
    assert attach_call["claude_env"] == []


def test_a_large_paste_reaches_a_reading_client(fake_claude: FakeClaude) -> None:
    fake_claude.screen(ID, "real_idle", after="real_midturn_bash")
    att = open_attach(fake_claude)
    try:
        assert att.wait_for(lambda rows: view.parse_view(rows).recognised, 10.0)
        big = "x" * 20_000
        att.paste(big)
        att.enter()
        assert att.wait_for(lambda rows: view.parse_view(rows).kind == view.BUSY, 10.0)
    finally:
        att.detach()
    assert big.encode() in fake_claude.typed()


def test_a_write_the_client_never_accepts_times_out(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.screen(ID, "real_idle")
    att = open_attach(fake_claude)

    def full(fd: int, data: bytes) -> int:  # the pty buffer stays full: every write would block
        del fd, data
        raise BlockingIOError

    try:
        with monkeypatch.context() as patch:  # undoes only these patches, not the test's HOME
            patch.setattr(attach_pty.os, "write", full)
            with pytest.raises(NotTypedError, match=r"did not accept 20 bytes within 0\.5 s"):
                att.write(b"y" * 20, timeout=0.5)
    finally:
        att.detach(timeout=10.0)


def test_a_write_that_stops_part_way_or_at_enter_may_have_typed(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.screen(ID, "real_idle")
    att = open_attach(fake_claude)
    left = [5]  # the client takes 5 bytes, then goes away

    def partial(fd: int, data: bytes) -> int:
        del fd, data
        if not left:
            raise OSError
        return left.pop()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(attach_pty.os, "write", partial)
            for step in (lambda: att.write(b"y" * 20), att.enter):
                with pytest.raises(CcError, match="went away") as caught:
                    step()
                assert not isinstance(caught.value, NotTypedError)
            with pytest.raises(NotTypedError, match="went away"):
                att.paste("hello")
    finally:
        att.detach(timeout=10.0)


def test_a_client_that_draws_nothing_times_out(fake_claude: FakeClaude) -> None:
    att = open_attach(fake_claude)  # no screen file: the fake stays silent
    try:
        assert not att.wait_for(lambda rows: view.parse_view(rows).recognised, 0.5)
        assert att.rows() == []
    finally:
        assert att.detach() == 0


def test_detach_kills_a_client_that_ignores_ctrl_z(fake_claude: FakeClaude) -> None:
    (fake_claude.bin_dir / "claude").write_text("#!/bin/sh\nwhile :; do sleep 1; done\n")
    att = open_attach(fake_claude)
    assert att.alive
    code = att.detach(timeout=0.5)
    assert code is not None
    assert code != 0


def test_write_after_exit_is_an_error(fake_claude: FakeClaude) -> None:
    (fake_claude.bin_dir / "claude").write_text("#!/bin/sh\nexit 0\n")
    att = open_attach(fake_claude)
    att.process.wait(timeout=5)
    while att.pump(0.05):
        pass
    os.close(att.fd)
    with pytest.raises(CcError, match="went away"):
        att.write(b"x")


def test_a_client_ccs_runs_is_noted_while_it_runs(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Another ccs must not take a send's own `claude attach` for a terminal (issue #58)."""
    monkeypatch.setattr(attach_pty, "helpers_dir", lambda: tmp_path / "helpers")
    fake_claude.screen(ID, "real_idle")
    att = open_attach(fake_claude)
    entry = tmp_path / "helpers" / str(att.process.pid)
    try:
        assert entry.read_text() == str(os.getpid())
        table = process_tree.ProcessTable(
            {att.process.pid: process_tree.Process(att.process.pid, os.getpid(), "claude")}
        )
        assert attach_pty.helper_pids(table) == frozenset({att.process.pid})
    finally:
        att.detach()
    assert not entry.exists()


def test_detach_cleans_up_when_reading_fails(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An error while the client draws its last frame must not leave it attached."""
    monkeypatch.setattr(attach_pty, "helpers_dir", lambda: tmp_path / "helpers")
    (fake_claude.bin_dir / "claude").write_text("#!/bin/sh\nwhile :; do sleep 1; done\n")
    att = open_attach(fake_claude)
    entry = tmp_path / "helpers" / str(att.process.pid)
    assert entry.exists()

    def broken(_self: attach_pty.Attachment, _timeout: float) -> bool:
        msg = "unreadable frame"
        raise RuntimeError(msg)

    real_kill = att.process.kill

    def kill_then_fail() -> None:  # a cleanup error must not hide the first one
        real_kill()
        att.process.wait(timeout=5)
        msg = "cleanup failed"
        raise OSError(msg)

    monkeypatch.setattr(attach_pty.Attachment, "pump", broken)
    monkeypatch.setattr(att.process, "kill", kill_then_fail)
    with pytest.raises(RuntimeError, match="unreadable frame"):
        att.detach(timeout=2.0)
    assert not att.alive
    assert not entry.exists()
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(att.fd)
