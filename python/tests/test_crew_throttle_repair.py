"""Owner repair of a damaged send limit file: https://github.com/Richard-Lynch/agent-sessions/issues/155"""

import json
import os
import threading
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, sessions
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.test_crew_rooms import _room_setup, _sends

DAMAGED = b'{"id": "x", "at": "never"}\n'


def _damage(ctx, sender, content=DAMAGED):
    path = mailbox._throttle_path(ctx, sender)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _copies(path):
    return sorted(path.parent.glob(f"{path.name}.damaged-*"))


def _owner(monkeypatch, ctx):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(None, "unknown", "env"))


def test_a_damaged_file_blocks_only_its_sender_and_the_error_names_file_and_command(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    with pytest.raises(SourceUnreadableError) as raised:
        _sends(ctx, ids, callers[0])["direct"]("hello")
    assert str(path) in str(raised.value)
    assert f"ccs crew repair {ids[0]}" in str(raised.value)
    assert "timestamp" not in str(raised.value)
    # another sender is not affected
    mailbox.send(ctx, callers[1], ids[0], "reply")


def test_a_hashed_file_name_gets_a_repair_command_that_works(ctx, fake_claude, monkeypatch):
    ctx, _, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, "cc")
    with pytest.raises(SourceUnreadableError) as raised:
        mailbox._throttle_recent(ctx, "cc")
    assert f"ccs crew repair {path.stem}" in str(raised.value)
    assert mailbox.repair_throttle(ctx, path.stem).state == "repaired"
    assert mailbox._throttle_recent(ctx, "cc")


def test_repair_keeps_a_copy_then_the_sender_waits_a_full_window(ctx, fake_claude, monkeypatch):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=3)
    path = _damage(ctx, ids[0])
    result = mailbox.repair_throttle(ctx, ids[0])
    assert result.state == "repaired"
    assert result.copy is not None
    assert result.copy.read_bytes() == DAMAGED
    assert result.copy.stat().st_mode & 0o777 == 0o600
    assert path.stat().st_mode & 0o777 == 0o600
    for kind, send in _sends(ctx, ids, callers[0]).items():
        with pytest.raises(CcError, match=r"max_sends_per_minute|throttled"):
            send(f"hello {kind}")
    # Every row is a well-formed send inside the window, so an older reader counts the same.
    rows = mailbox._throttle_parse(path.read_bytes())
    assert len(rows) == 3
    assert {r["to"] for r in rows} == {None}
    soon = datetime.now(tz=UTC) - timedelta(seconds=55)
    assert all(datetime.fromisoformat(str(r["at"])) > soon for r in rows)
    # after the window the sender sends again
    old = (datetime.now(tz=UTC) - timedelta(seconds=61)).isoformat()
    path.write_text("".join(json.dumps({**r, "at": old}) + "\n" for r in rows))
    mailbox.send(ctx, callers[0], ids[1], "later")


def test_repair_never_overwrites_an_earlier_copy_or_follows_a_link(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    victim = path.parent / "victim.txt"
    victim.write_text("keep")
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    (path.parent / f"{path.name}.damaged-{stamp}").symlink_to(victim)
    first = mailbox.repair_throttle(ctx, ids[0]).copy
    assert victim.read_text() == "keep"
    path.write_bytes(b"second damage\n")
    second = mailbox.repair_throttle(ctx, ids[0]).copy
    assert first is not None
    assert second is not None
    assert first != second
    assert first.read_bytes() == DAMAGED
    assert second.read_bytes() == b"second damage\n"


def test_repair_changes_nothing_when_the_file_is_healthy_or_missing(ctx, fake_claude, monkeypatch):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch)
    assert mailbox.repair_throttle(ctx, ids[0]).state == "missing"
    assert not mailbox._throttle_path(ctx, ids[0]).exists()
    mailbox.send(ctx, callers[0], ids[1], "hello")
    path = mailbox._throttle_path(ctx, ids[0])
    before = path.read_bytes()
    assert mailbox.repair_throttle(ctx, ids[0]).state == "healthy"
    assert path.read_bytes() == before
    assert _copies(path) == []


def test_repair_refuses_an_unreadable_file_without_touching_it(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = mailbox._throttle_path(ctx, ids[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()  # a directory where the file belongs
    with pytest.raises(SourceUnreadableError, match="not damaged"):
        mailbox.repair_throttle(ctx, ids[0])
    with pytest.raises(SourceUnreadableError, match="not damaged"):
        mailbox._throttle_recent(ctx, ids[0])
    assert path.is_dir()
    assert _copies(path) == []


def test_a_crash_at_any_step_leaves_a_refusing_file_or_the_repaired_one(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch, limit=2)
    path = _damage(ctx, ids[0])

    def crash_after_copy(*args):
        msg = "crash"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(mailbox, "_throttle_replace", crash_after_copy)
        with pytest.raises(OSError, match="crash"):
            mailbox.repair_throttle(ctx, ids[0])
    assert path.read_bytes() == DAMAGED  # still damaged, still refusing
    assert len(_copies(path)) == 1
    with pytest.raises(SourceUnreadableError):
        mailbox._throttle_recent(ctx, ids[0])
    real_fsync = os.fsync

    def crash_in_copy(fd):
        real_fsync(fd)
        msg = "crash"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(mailbox.os, "fsync", crash_in_copy)
        with pytest.raises(CcError, match="cannot keep a copy"):
            mailbox.repair_throttle(ctx, ids[0])
    assert path.read_bytes() == DAMAGED
    assert len(_copies(path)) == 1  # the half-written copy was removed
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"


@pytest.mark.parametrize("damaged", [True, False])
def test_a_repair_and_a_send_at_the_same_moment_lose_no_records(
    ctx, fake_claude, monkeypatch, damaged
):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=1000)
    path = mailbox._throttle_path(ctx, ids[0])
    if damaged:
        _damage(ctx, ids[0])
    outcomes: list[str] = []

    def send(number: int) -> None:
        try:
            mailbox.send(ctx, callers[0], ids[1], f"message {number}")
            outcomes.append("sent")
        except SourceUnreadableError:
            outcomes.append("refused")
        except CcError:
            outcomes.append("throttled")

    threads = [threading.Thread(target=send, args=(n,)) for n in range(6)]
    threads.append(threading.Thread(target=mailbox.repair_throttle, args=(ctx, ids[0])))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    rows = mailbox._throttle_parse(path.read_bytes())
    sent = outcomes.count("sent")
    assert sent == len([r for r in rows if r["body"] is not None])
    assert len(_copies(path)) == int(damaged)
    if not damaged:
        assert sent == 6  # a repair of a healthy file takes nothing from the sends


def test_the_repair_command_is_for_the_owner_only(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    runner = CliRunner()
    for who in (
        identity.Caller(ids[1], "session", "env"),
        identity.Caller(None, "session", "env"),
    ):
        monkeypatch.setattr(identity, "caller", lambda *args, who=who: who)
        result = runner.invoke(cli.app, ["crew", "repair", ids[0]])
        assert result.exit_code != 0
        assert "only the owner" in result.output
    assert path.read_bytes() == DAMAGED
    assert _copies(path) == []
    _owner(monkeypatch, ctx)
    result = runner.invoke(cli.app, ["crew", "repair", ids[0]])
    assert result.exit_code == 0, result.output
    assert "kept the damaged file as" in result.output
    again = runner.invoke(cli.app, ["crew", "repair", ids[0]])
    assert "healthy; nothing changed" in again.output


def test_the_repair_command_takes_a_name_cli_and_a_file_name(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    _owner(monkeypatch, ctx)
    runner = CliRunner()
    _damage(ctx, "cli")
    assert "repaired" in runner.invoke(cli.app, ["crew", "repair", "cli"]).output
    path = _damage(ctx, ids[2])
    name = sessions.read(ctx.paths)[ids[2]].name
    assert name
    assert "repaired" in runner.invoke(cli.app, ["crew", "repair", name]).output
    assert _copies(path)
    assert runner.invoke(cli.app, ["crew", "repair", "nobody-here"]).exit_code != 0


def test_doctor_reports_a_damaged_file_without_changing_it(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    lonely = mailbox._throttle_path(ctx, ids[1])
    lonely.mkdir(parents=True)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert str(path) in result.output
    assert f"ccs crew repair {path.stem}" in result.output
    assert str(lonely) in result.output
    assert "not damaged" in result.output
    assert result.exit_code != 0
    assert path.read_bytes() == DAMAGED
    assert _copies(path) == []
