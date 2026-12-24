"""Owner repair of a damaged send limit file: https://github.com/Richard-Lynch/agent-sessions/issues/155"""

import json
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core, sessions
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.test_crew import record
from tests.test_crew_rooms import DAMAGED as ROW_DAMAGE
from tests.test_crew_rooms import _limited, _room_setup, _sends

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
        with pytest.raises(CcError, match=r"repaired|throttled"):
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
    monkeypatch.setattr(mailbox, "_stamp", lambda: "fixed")
    (path.parent / f"{path.name}.damaged-fixed").symlink_to(victim)
    (path.parent / f"{path.name}.damaged-fixed-1").write_bytes(b"earlier")
    first = mailbox.repair_throttle(ctx, ids[0]).copy
    assert victim.read_text() == "keep"
    path.write_bytes(b"second damage\n")
    second = mailbox.repair_throttle(ctx, ids[0]).copy
    assert first is not None
    assert second is not None
    assert first != second
    assert (path.parent / f"{path.name}.damaged-fixed-1").read_bytes() == b"earlier"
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


def _overlap(monkeypatch, target, name):
    """Run `target` paused at `name` (inside the lock); returns (inside, release) events."""
    inside, release = threading.Event(), threading.Event()
    real = getattr(mailbox, name)

    def paused(*args, **kwargs):
        inside.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(mailbox, name, paused)
    return inside, release


def test_a_send_waits_while_a_repair_holds_the_lock(ctx, fake_claude, monkeypatch):
    """Without repair's lock the send reads the damaged file at once and is refused as damaged."""
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=1000)
    path = _damage(ctx, ids[0])
    inside, release = _overlap(monkeypatch, None, "_quarantine_copy")
    outcome: list[BaseException | None] = []
    repair = threading.Thread(target=mailbox.repair_throttle, args=(ctx, ids[0]))
    repair.start()
    assert inside.wait(10)

    def send():
        try:
            mailbox.send(ctx, callers[0], ids[1], "hello")
            outcome.append(None)
        except CcError as error:
            outcome.append(error)

    sender = threading.Thread(target=send)
    sender.start()
    sender.join(0.5)
    assert sender.is_alive()  # blocked on the lock the repair holds
    release.set()
    repair.join(10)
    sender.join(10)
    error = outcome[0]
    assert isinstance(error, CcError)
    assert not isinstance(error, SourceUnreadableError)  # it saw the repaired file
    assert "repaired" in str(error)
    assert len(_copies(path)) == 1


def test_a_repair_waits_while_a_send_holds_the_lock(ctx, fake_claude, monkeypatch):
    """The record of a send in progress is not lost to a repair that read the file earlier."""
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=1000)
    inside, release = _overlap(monkeypatch, None, "_write")
    sender = threading.Thread(target=mailbox.send, args=(ctx, callers[0], ids[1], "hello"))
    sender.start()
    assert inside.wait(10)  # the send has reserved its slot and holds the lock
    results = []
    repair = threading.Thread(target=lambda: results.append(mailbox.repair_throttle(ctx, ids[0])))
    repair.start()
    repair.join(0.5)
    assert repair.is_alive()
    release.set()
    sender.join(10)
    repair.join(10)
    assert results[0].state == "healthy"
    rows = mailbox._throttle_parse(mailbox._throttle_path(ctx, ids[0]).read_bytes())
    assert [r["body"] for r in rows] == ["hello"]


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


def _state_snapshot(ctx):
    """Every path under the state folder with its content, or its target if it is a link."""
    found: dict[str, str | bytes | None] = {}
    for path in sorted(ctx.paths.state_dir.rglob("*")):
        if path.is_symlink():
            found[str(path)] = str(path.readlink())
        elif path.is_file():
            found[str(path)] = path.read_bytes()
        else:
            found[str(path)] = None
    return found


def _escape_refs(ctx):
    throttle = mailbox._throttle_dir(ctx)
    return {
        "dotdot": ".." + "/" * 56 + "events",
        "absolute": str(ctx.paths.state_dir / "crew" / "events"),
        "uppercase": "A" * 64,
        "non-hex": "g" * 64,
        "dots": ".",
        "link": "ab" * 32,
        "linked folder": "cd" * 32,
        "outside": str(throttle),
    }


@pytest.mark.parametrize(
    "case",
    ["dotdot", "absolute", "uppercase", "non-hex", "dots", "link", "linked folder", "outside"],
)
def test_repair_never_touches_anything_but_a_throttle_file_it_made(
    ctx, fake_claude, monkeypatch, case
):
    ctx, _, _ = _room_setup(ctx, fake_claude, monkeypatch)
    crew = ctx.paths.state_dir / "crew"
    crew.mkdir(parents=True, exist_ok=True)
    (crew / "events.jsonl").write_text('{"event": "audit"}\n')
    throttle = mailbox._throttle_dir(ctx)
    throttle.mkdir(parents=True, exist_ok=True)
    (throttle / ("A" * 64 + ".jsonl")).write_text("garbage\n")
    (throttle / ("g" * 64 + ".jsonl")).write_text("garbage\n")
    precious = crew / "precious.jsonl"
    precious.write_text("garbage\n")
    (throttle / ("ab" * 32 + ".jsonl")).symlink_to(precious)  # a linked throttle file
    elsewhere = ctx.paths.state_dir / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / ("cd" * 32 + ".jsonl")).write_text("garbage\n")
    before = _state_snapshot(ctx)
    try:
        result = mailbox.repair_throttle(ctx, _escape_refs(ctx)[case])
    except CcError:
        pass
    else:  # a name ccs makes that has no file in the throttle folder: nothing to repair
        assert result.state == "missing"
    assert _state_snapshot(ctx) == before


def test_repair_refuses_a_linked_throttle_folder_but_not_a_linked_parent(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    throttle = mailbox._throttle_dir(ctx)
    throttle.mkdir(parents=True, exist_ok=True)
    (throttle / f"{ids[0]}.jsonl").write_bytes(DAMAGED)
    # the throttle folder itself linked elsewhere: refused, nothing changes
    moved = throttle.with_name("moved")
    throttle.rename(moved)
    throttle.symlink_to(moved)
    before = _state_snapshot(ctx)
    with pytest.raises(CcError, match="link"):
        mailbox.repair_throttle(ctx, ids[0])
    assert _state_snapshot(ctx) == before
    throttle.unlink()
    moved.rename(throttle)
    # a linked parent (`crew` moved elsewhere on purpose) is the owner's choice: repair works
    crew = ctx.paths.state_dir / "crew"
    elsewhere = ctx.paths.state_dir.parent / "crew-elsewhere"
    crew.rename(elsewhere)
    crew.symlink_to(elsewhere)
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"


def test_the_replacement_never_writes_through_a_planted_link(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    target = ctx.paths.state_dir / "crew" / "events.jsonl"
    target.write_text("audit\n")
    for guess in (f".{path.name}.{os.getpid()}.tmp", f"{path.name}.{os.getpid()}.tmp"):
        (path.parent / guess).symlink_to(target)
    mailbox.repair_throttle(ctx, ids[0])
    assert target.read_text() == "audit\n"
    mailbox.repair_throttle(ctx, ids[0])  # a second repair of the healthy file leaves no temp
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp") and not p.is_symlink()]
    assert path.stat().st_mode & 0o777 == 0o600


def test_the_replacement_is_exclusive_and_removed_on_failure(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])

    def fail(self, target):
        msg = "disk gone"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(type(path), "replace", fail)
        with pytest.raises(CcError, match="cannot write send throttle"):
            mailbox.repair_throttle(ctx, ids[0])
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []
    assert path.read_bytes() == DAMAGED


def test_a_failed_replacement_closes_the_temporary_file_exactly_once(ctx, fake_claude, monkeypatch):
    # A number closed twice may by then be another thread's file (a crew_wait reader's, say).
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0])
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(name, *args, **kwargs):
        fd = real_open(name, *args, **kwargs)
        if str(name).endswith(".tmp"):
            opened.append(fd)
            closed.clear()  # only what happens to the number from now on counts
        return fd

    def spy_close(fd):
        closed.append(fd)
        real_close(fd)

    def fail(self, target):
        msg = "disk gone"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(type(path), "replace", fail)
        patched.setattr(mailbox.os, "open", spy_open)
        patched.setattr(mailbox.os, "close", spy_close)
        with pytest.raises(CcError, match="cannot write send throttle"):
            mailbox.repair_throttle(ctx, ids[0])
    assert len(opened) == 1
    assert closed.count(opened[0]) == 1
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


def _repaired_row_at(ctx, ids, shift):
    path = mailbox._throttle_path(ctx, ids[0])
    rows = mailbox._throttle_parse(path.read_bytes())
    moved = (datetime.now(tz=UTC) + shift).isoformat()
    path.write_text("".join(json.dumps({**r, "at": moved}) + "\n" for r in rows))
    return path


def test_a_row_more_than_a_window_ahead_is_damage_everywhere_and_repairable(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch)
    year = '{"id": "x", "at": "2999-01-01T00:00:00+00:00"}\n'
    _damage(ctx, ids[0], year.encode())
    with pytest.raises(SourceUnreadableError, match="is damaged"):
        mailbox.send(ctx, callers[0], ids[1], "hello")
    assert [t for _, t in mailbox.damaged_throttles(ctx)]
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"
    # the clock set back an hour after a repair: reported and repairable, not blocked for an hour
    path = _repaired_row_at(ctx, ids, timedelta(hours=1))
    assert [t for _, t in mailbox.damaged_throttles(ctx)]
    with pytest.raises(SourceUnreadableError, match="is damaged"):
        mailbox.send(ctx, callers[0], ids[1], "hello")
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"
    assert len(_copies(path)) == 2


def test_a_row_thirty_seconds_ahead_behaves_as_before(ctx, fake_claude, monkeypatch):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=3)
    mailbox.send(ctx, callers[0], ids[1], "first")
    path = _repaired_row_at(ctx, ids, timedelta(seconds=30))
    assert mailbox.damaged_throttles(ctx) == []
    mailbox.send(ctx, callers[0], ids[1], "second")  # counted, under the limit
    assert len(mailbox._throttle_parse(path.read_bytes())) == 2


@pytest.mark.parametrize("mark", ["true", '"false"', "1", "null", "false"])
def test_a_cooldown_mark_is_only_valid_as_true_on_a_repair_row(ctx, fake_claude, monkeypatch, mark):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch)
    now = datetime.now(tz=UTC).isoformat()
    row = f'{{"id": "x", "at": "{now}", "to": null, "body": null, "cooldown": {mark}}}\n'
    _damage(ctx, ids[0], row.encode())
    assert mailbox.damaged_throttles(ctx)  # an ordinary row carrying the mark is damage
    with pytest.raises(SourceUnreadableError, match="is damaged"):
        mailbox.send(ctx, callers[0], ids[1], "hello")
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"
    for kind, send in _sends(ctx, ids, callers[0]).items():
        with pytest.raises(CcError, match=r"repaired|throttled"):
            send(kind)


def test_a_repair_row_with_the_mark_true_is_healthy(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    _damage(ctx, ids[0])
    mailbox.repair_throttle(ctx, ids[0])
    assert mailbox.damaged_throttles(ctx) == []
    assert mailbox.repair_throttle(ctx, ids[0]).state == "healthy"


def test_the_mark_survives_rewrites_within_the_minute_and_goes_after_it(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=3)
    _damage(ctx, ids[0])
    mailbox.repair_throttle(ctx, ids[0])
    path = mailbox._throttle_path(ctx, ids[0])

    def marked():
        return [r for r in mailbox._throttle_parse(path.read_bytes()) if r.get("cooldown") is True]

    assert len(marked()) == 3
    mailbox.send(ctx, callers[1], ids[0], "another sender")  # another sender's send
    assert len(marked()) == 3
    message: dict[str, object] = {
        "id": "m1",
        "at": mailbox._now(),
        "to": ids[1],
        "body": "b",
        "from": ids[0],
    }
    mailbox._throttle_record(ctx, ids[0], message)  # the same sender's reservation ...
    mailbox._throttle_record(ctx, ids[0], message, refused=True)  # ... and its release
    assert len(marked()) == 3
    with pytest.raises(CcError, match="repaired"):
        mailbox.send(ctx, callers[0], ids[1], "hello")
    old = (datetime.now(tz=UTC) - timedelta(seconds=61)).isoformat()
    rows = mailbox._throttle_parse(path.read_bytes())
    path.write_text("".join(json.dumps({**r, "at": old}) + "\n" for r in rows))
    mailbox.send(ctx, callers[0], ids[1], "after the minute")
    assert marked() == []


def test_a_named_pipe_in_place_of_a_throttle_file_hangs_nothing(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = mailbox._throttle_path(ctx, ids[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    outcome: list[object] = []

    def run():
        try:
            mailbox.repair_throttle(ctx, ids[0])
        except SourceUnreadableError as error:
            outcome.append(error)
        try:
            mailbox._throttle_recent(ctx, ids[0])
        except SourceUnreadableError as error:
            outcome.append(error)
        outcome.append(mailbox.damaged_throttles(ctx))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive()  # nothing blocked on the pipe
    assert len(outcome) == 3
    assert "not a regular file" in str(outcome[0])
    assert "not a regular file" in str(outcome[1])
    assert path.is_fifo()


def test_a_repaired_sender_waits_a_full_window_whatever_limit_the_reader_has(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch, limit=3)
    _damage(ctx, ids[0])
    mailbox.repair_throttle(ctx, ids[0])
    for limit in (3, 4, 10**9):
        reader = _limited(ctx, limit)
        for kind, send in _sends(reader, ids, callers[0]).items():
            with pytest.raises(CcError, match=r"repaired|throttled"):
                send(f"hello {kind} {limit}")
    assert not mailbox._throttle_path(ctx, ids[1]).exists()


@pytest.mark.parametrize("damage", list(ROW_DAMAGE))
def test_every_damage_the_sends_refuse_can_be_repaired_and_is_reported(
    ctx, fake_claude, monkeypatch, damage
):
    """Doctor and repair see exactly what the sends refuse: no row passes one and fails another."""
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    path = _damage(ctx, ids[0], ROW_DAMAGE[damage].encode())
    reported = mailbox.damaged_throttles(ctx)
    assert [text for found, text in reported if str(path) in found]
    assert mailbox.repair_throttle(ctx, ids[0]).state == "repaired"
    assert mailbox.damaged_throttles(ctx) == []


@pytest.mark.parametrize("damage", ["no timezone", "date only"])
def test_a_time_a_reader_cannot_compare_is_damage_for_sends(ctx, fake_claude, monkeypatch, damage):
    ctx, ids, callers = _room_setup(ctx, fake_claude, monkeypatch)
    _damage(ctx, ids[0], ROW_DAMAGE[damage].encode())
    with pytest.raises(SourceUnreadableError, match="is damaged"):
        mailbox.send(ctx, callers[0], ids[1], "hello")


def test_one_nested_file_does_not_stop_the_rest_of_doctor(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    _damage(ctx, ids[0], b"[" * 200000 + b"\n")
    _damage(ctx, ids[1])
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert str(mailbox._throttle_path(ctx, ids[0])) in result.output
    assert str(mailbox._throttle_path(ctx, ids[1])) in result.output
    assert "config:" in result.output  # the report after the throttle lines still printed


def test_an_ambiguous_session_name_is_refused_and_never_falls_back(ctx, fake_claude, monkeypatch):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    for key in ids[:2]:
        sessions.update(ctx.paths, key, lambda _: replace(record(), name="cc", crew=None))
    system = _damage(ctx, "cc")
    before = _state_snapshot(ctx)
    with pytest.raises(CcError) as raised:
        mailbox.repair_throttle(ctx, "cc")
    assert ids[0] in str(raised.value)
    assert ids[1] in str(raised.value)
    assert _state_snapshot(ctx) == before
    assert system.read_bytes() == DAMAGED


def test_a_name_shared_by_a_session_and_a_system_sender_is_refused_with_both_ways(
    ctx, fake_claude, monkeypatch
):
    ctx, ids, _ = _room_setup(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[0], lambda _: replace(record(), name="cc", crew=None))
    system = _damage(ctx, "cc")
    with pytest.raises(CcError) as raised:
        mailbox.repair_throttle(ctx, "cc")
    assert ids[0] in str(raised.value)
    assert system.stem in str(raised.value)
    assert system.read_bytes() == DAMAGED
    assert mailbox.repair_throttle(ctx, system.stem).state == "repaired"  # naming it works


def test_a_system_sender_is_repaired_by_name_when_no_session_has_it(ctx, fake_claude, monkeypatch):
    ctx, _, _ = _room_setup(ctx, fake_claude, monkeypatch)
    _damage(ctx, "cc")
    assert mailbox.repair_throttle(ctx, "cc").state == "repaired"


def test_doctor_prints_no_command_for_a_name_ccs_did_not_make_and_escapes_it(
    ctx, fake_claude, monkeypatch
):
    ctx, _, _ = _room_setup(ctx, fake_claude, monkeypatch)
    folder = mailbox._throttle_dir(ctx)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "x; id #\x1b[31m.jsonl").write_bytes(DAMAGED)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert "x; id #" in result.output
    assert "\x1b" not in result.output
    assert "\\x1b" in result.output
    assert "ccs crew repair x" not in result.output
    assert "will not repair" in result.output
    assert result.exit_code != 0


def test_doctor_reports_an_unlistable_throttle_folder_and_a_missing_one_is_fine(
    ctx, fake_claude, monkeypatch
):
    ctx, _, _ = _room_setup(ctx, fake_claude, monkeypatch)
    folder = mailbox._throttle_dir(ctx)
    assert mailbox.damaged_throttles(ctx) == []  # no folder at all: clean
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("a file where the folder belongs")
    found = mailbox.damaged_throttles(ctx)
    assert len(found) == 1
    assert "cannot be listed" in found[0][1]
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code != 0
    assert "cannot be listed" in result.output
