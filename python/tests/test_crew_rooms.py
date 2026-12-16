"""Open room membership and delivery."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastmcp import Client
from typer.testing import CliRunner

from agent_sessions import cli, core, sessions
from agent_sessions.crew import identity, mailbox, results, rooms
from agent_sessions.errors import CcError
from agent_sessions.mcp_server import server
from tests.conftest import pasted
from tests.test_crew import record
from tests.test_crew_mailbox import setup_mail
from tests.test_mcp import call, refused


def test_rooms_fanout(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids]
    notices = []
    monkeypatch.setattr(core, "send_message", pasted(lambda _uuid, text: notices.append(text)))
    with pytest.raises(CcError):
        rooms.join(ctx, callers[0], "../bad")
    rooms.join(ctx, callers[0], "review", "topic")
    rooms.join(ctx, callers[0], "review")
    rooms.join(ctx, callers[1], "review")
    with pytest.raises(CcError):
        mailbox.send(ctx, callers[2], "room:review", "hello")
    rooms.join(ctx, callers[2], "review")
    live[2] = replace(live[2], kind="transcript", pid=None)
    result = mailbox.send(ctx, callers[0], "room:review", "hello")
    deliveries = result["results"]
    assert isinstance(deliveries, list)
    assert len(deliveries) == 2
    assert len(rooms.history(ctx, "review")) == 1
    first = mailbox.inbox(ctx, ids[1], room="review")["messages"]
    second = mailbox.inbox(ctx, ids[2], room="review")["messages"]
    assert isinstance(first, list)
    assert first[0]["body"] == "hello"
    assert isinstance(second, list)
    assert second[0]["delivery_status"] == "pending"
    assert notices[0].startswith("[room review ")
    live[2] = replace(live[2], kind="interactive", pid=123)
    rooms.leave(ctx, callers[2], "review")
    rooms.leave(ctx, callers[2], "review")
    data = rooms.read(ctx, "review")
    assert data is not None
    assert len(rooms.members(data)) == 2


def test_visible_members_keep_membership_across_stop_and_resume(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for uuid in ids:
        rooms.join(ctx, identity.Caller(uuid, "session", "env"), "review")
    data = rooms.read(ctx, "review")
    assert data is not None
    live[1] = replace(live[1], pid=None)
    live.pop(2)
    shown = rooms.visible_members(ctx, data, live)
    assert [member["uuid"] for member in shown] == [ids[0]]
    assert shown[0]["state"] == live[0].state.value
    stored = rooms.read(ctx, "review")
    assert stored is not None
    assert len(rooms.members(stored)) == 3
    live[1] = replace(live[1], pid=123, status="idle", raw_state=None)
    assert [member["uuid"] for member in rooms.visible_members(ctx, data, live)] == ids[:2]


def test_room_cap(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    ctx = replace(
        ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, max_room_members=1))
    )
    rooms.join(ctx, identity.Caller(ids[0], "session", "env"), "review")
    with pytest.raises(CcError, match="full"):
        rooms.join(ctx, identity.Caller(ids[1], "session", "env"), "review")


def test_membership_refusals_are_audited(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    with pytest.raises(CcError):
        rooms.join(ctx, who, "../bad")
    with pytest.raises(CcError):
        rooms.leave(ctx, who, "absent")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines()
    ]
    failures = [event for event in events if event.get("kind") == "failure"]
    assert [(event["action"], event["session"]) for event in failures] == [
        ("room-join", ids[0]),
        ("room-leave", ids[0]),
    ]


def test_room_wait_message(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    first = identity.Caller(ids[0], "session", "env")
    second = identity.Caller(ids[1], "session", "env")
    rooms.join(ctx, first, "review")
    rooms.join(ctx, second, "review")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds):
        elapsed[0] += seconds
        mailbox.send(ctx, second, "room:review", "hello")

    async def progress(current, total):
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(
            ctx, first, results.WaitRequest("room", "review", "message", "any", 5), progress
        )
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 2


def test_room_wait_message_when_sender_leaves(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    first = identity.Caller(ids[0], "session", "env")
    second = identity.Caller(ids[1], "session", "env")
    rooms.join(ctx, first, "review")
    rooms.join(ctx, second, "review")
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds):
        elapsed[0] += seconds
        mailbox.send(ctx, second, "room:review", "hello")
        rooms.leave(ctx, second, "review")

    async def progress(current, total):
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(
            ctx, first, results.WaitRequest("room", "review", "message", "any", 5), progress
        )
    )
    assert response["outcome"] == "satisfied"


@pytest.mark.parametrize("baseline", ["time", "cursor"])
def test_room_wait_since_includes_departed_sender(ctx, fake_claude, monkeypatch, baseline):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    first = identity.Caller(ids[0], "session", "env")
    second = identity.Caller(ids[1], "session", "env")
    rooms.join(ctx, first, "review")
    rooms.join(ctx, second, "review")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    event = {"kind": "test", "at": "2026-01-01T00:00:00Z"}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")
    since = event["at"] if baseline == "time" else str(path.stat().st_size)
    mailbox.send(ctx, second, "room:review", "hello")
    rooms.leave(ctx, second, "review")

    async def progress(current, total):
        pass

    response = asyncio.run(
        results.wait(
            ctx, first, results.WaitRequest("room", "review", "message", "any", 1, since), progress
        )
    )
    assert response["outcome"] == "satisfied"


def test_concurrent_joins(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda who: rooms.join(ctx, who, "review"), callers))
    data = rooms.read(ctx, "review")
    assert data is not None
    assert {m["uuid"] for m in rooms.members(data)} == set(ids)


def test_room_acceptance_and_single_throttle_charge(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    ctx = replace(
        ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, max_sends_per_minute=2))
    )
    callers = [identity.Caller(key, "session", "env") for key in ids]
    notices = []
    monkeypatch.setattr(
        core, "send_message", pasted(lambda uuid, text: notices.append((uuid, text)))
    )
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    for who in callers:
        rooms.join(ctx, who, "review")
    sent = mailbox.send(ctx, callers[0], "room:review", "first")
    assert {uuid for uuid, _ in notices} == set(ids[1:])
    room_msg_id = sent["room_msg_id"]
    assert isinstance(room_msg_id, str)
    assert all(text.startswith(f"[room review {room_msg_id[:8]} from ") for _, text in notices)

    async def room_inbox():
        async with Client(server) as client:
            return (await client.call_tool("crew_inbox", {"room": "review"})).data

    for who in callers[1:]:
        monkeypatch.setattr(identity, "caller", lambda *args, caller=who: caller)
        inbox = asyncio.run(room_inbox())
        assert isinstance(inbox, dict)
        messages = inbox["messages"]
        assert len(messages) == 1
        assert messages[0]["body"] == "first"
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(None, "cli", "env"))
    output = CliRunner().invoke(cli.app, ["crew", "room", "review"])
    assert output.exit_code == 0
    assert json.loads(output.stdout)["messages"][0]["body"] == "first"
    mailbox.send(ctx, callers[0], "room:review", "second")
    with pytest.raises(CcError, match="throttled"):
        mailbox.send(ctx, callers[0], "room:review", "third")


@pytest.mark.parametrize("until", ["idle", "reply"])
def test_room_wait_member_conditions(ctx, fake_claude, monkeypatch, until):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids]
    for who in callers:
        rooms.join(ctx, who, "review")
    for index in (1, 2):
        live[index] = replace(live[index], kind="interactive", status="busy")
    transcripts = ctx.paths.projects_dir / "project"
    transcripts.mkdir(parents=True)
    elapsed = [0.0]
    monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds):
        elapsed[0] += seconds
        index = 1 if elapsed[0] == 2 else 2
        live[index] = replace(live[index], status="idle")
        if until == "reply":
            (transcripts / f"{ids[index]}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "done"}]},
                    }
                )
                + "\n"
            )

    async def progress(current, total):
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(
            ctx, callers[0], results.WaitRequest("room", "review", until, "all", 10), progress
        )
    )
    assert response["outcome"] == "satisfied"
    assert response["waited_s"] == 4


def test_room_tools_and_cli(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: who)
    assert call("crew_room_join", room="review", topic="work")
    assert call("crew_room_members", room="review")
    assert call("crew_rooms", joined_only=True)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["crew", "rooms"]).exit_code == 0
    assert runner.invoke(cli.app, ["crew", "room", "review"]).exit_code == 0
    assert runner.invoke(cli.app, ["crew", "room", "review", "send", "hello"]).exit_code == 0
    assert runner.invoke(cli.app, ["crew", "room", "review", "bad"]).exit_code != 0
    assert call("crew_room_leave", room="review")
    assert "join" in refused("crew_room_members", room="absent")


def test_unreadable_rooms_and_history(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    owner = identity.Caller(None, "cli", "env")
    rooms.join(ctx, who, "review")
    assert rooms.list_rooms(ctx, owner)[0]["member_count"] == 1
    with pytest.raises(CcError):
        rooms.list_rooms(ctx, owner, joined_only=True)
    file = rooms.path(ctx, "review")
    original = file.read_text()
    file.write_text("invalid")
    with pytest.raises(CcError, match="cannot read room"):
        rooms.read(ctx, "review")
    file.write_text("{}")
    with pytest.raises(CcError, match="invalid record"):
        rooms.read(ctx, "review")
    file.write_text(original)
    history = file.with_suffix(".jsonl")
    for contents in ("broken", "null\n", "broken\n"):
        history.write_text(contents)
        with pytest.raises(CcError, match="history"):
            rooms.history(ctx, "review")
    history.unlink()
    rooms.leave(ctx, who, "review")
    data = json.loads(file.read_text())
    data["created_at"] = "2000-01-01T00:00:00+00:00"
    file.write_text(json.dumps(data))
    assert rooms.empty_old(ctx) == ["review"]
    assert core._room_doctor_lines(ctx)


def test_room_refusals_and_throttle(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    first = identity.Caller(ids[0], "session", "env")
    owner = identity.Caller(None, "cli", "env")
    with pytest.raises(CcError, match="session caller"):
        rooms.join(ctx, owner, "review")
    with pytest.raises(CcError, match="does not exist"):
        rooms.leave(ctx, first, "review")
    with pytest.raises(CcError, match="does not exist"):
        mailbox.send(ctx, first, "room:review", "hello")
    rooms.join(ctx, first, "review")
    with pytest.raises(CcError, match="32 KiB"):
        mailbox.send(ctx, first, "room:review", "x" * (32 * 1024 + 1))
    mailbox.send(ctx, first, "room:review", "hello")
    with pytest.raises(CcError, match="throttled"):
        mailbox.send(ctx, first, "room:review", "hello")
    assert rooms.list_rooms(ctx, first, joined_only=True)[0]["last_message_at"]
    rooms.join(ctx, first, "other")
    rooms.leave(ctx, first, "other")
    assert len(rooms.list_rooms(ctx, first, joined_only=True)) == 1


def test_room_mcp_refuses_nonmembers(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: who)
    assert "join" in refused("crew_room_leave", room="absent")
    assert "join" in refused("crew_send", to="room:absent", text="hi")
    assert call("crew_rooms") == []
    rooms.join(ctx, who, "review")
    room = rooms.path(ctx, "review")
    history = room.with_suffix(".jsonl")
    history.write_text("broken")
    assert "history" in refused("crew_rooms")


def test_room_write_and_audit_failures_are_reported(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")

    def fail_replace(*args):
        msg = "disk unavailable"
        raise OSError(msg)

    monkeypatch.setattr("pathlib.Path.replace", fail_replace)
    with pytest.raises(CcError, match=r"cannot write room.*repair permissions"):
        rooms.join(ctx, who, "review")

    def fail_audit(*args):
        msg = "audit unavailable"
        raise OSError(msg)

    monkeypatch.setattr(identity, "append_audit_locked", fail_audit)
    with pytest.raises(CcError, match="cannot write crew audit"):
        rooms.join(ctx, who, "../bad")


def test_empty_room_with_invalid_timestamp_is_unreadable(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")
    rooms.leave(ctx, who, "review")
    file = rooms.path(ctx, "review")
    data = json.loads(file.read_text())
    data["created_at"] = "invalid"
    file.write_text(json.dumps(data))
    with pytest.raises(CcError, match="invalid room timestamp"):
        rooms.empty_old(ctx)


def test_room_send_reports_unreadable_throttle_timestamp(ctx, fake_claude, monkeypatch):
    """The sender's own throttle file replaced the all-mailboxes scan:
    https://github.com/Richard-Lynch/agent-sessions/issues/107"""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")
    path = mailbox._throttle_path(ctx, ids[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"id": "x", "at": "invalid"}\n')
    with pytest.raises(CcError, match="cannot read crew mailbox timestamp"):
        mailbox.send(ctx, who, "room:review", "hello")


def test_room_send_reports_history_write_failure(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")

    def fail_append(*args):
        msg = "disk unavailable"
        raise OSError(msg)

    monkeypatch.setattr(mailbox, "_append", fail_append)
    with pytest.raises(CcError, match="cannot write room mail"):
        mailbox.send(ctx, who, "room:review", "hello")


def test_room_send_refuses_stale_membership(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")
    file = rooms.path(ctx, "review")
    data = json.loads(file.read_text())
    data["members"].append({"uuid": ids[1], "name": "stale", "joined_at": "now"})
    file.write_text(json.dumps(data))
    original = rooms.require_session

    def without_stale_member(*args):
        records = original(*args)
        del records[ids[1]]
        return records

    monkeypatch.setattr(rooms, "require_session", without_stale_member)
    with pytest.raises(CcError, match="repair membership"):
        mailbox.send(ctx, who, "room:review", "hello")


def test_unrelated_room_wait_and_events(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(None), name="unrelated"))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(None), name="another"))
    first, second, third = [identity.Caller(key, "session", "env") for key in ids]
    rooms.join(ctx, first, "shared")
    rooms.join(ctx, second, "shared")
    rooms.join(ctx, third, "other")
    transcript = ctx.paths.projects_dir / "project" / f"{ids[1]}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "PRIVATE"}]}}
        )
        + "\n"
    )
    visible = results.events(ctx, first)["events"]
    assert any(e.get("room") == "shared" and e.get("session") == ids[1] for e in visible)
    assert not any(e.get("room") == "other" for e in visible)

    async def progress(current, total):
        pass

    async def sleep(seconds):
        mailbox.send(ctx, second, "room:shared", "hello")

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    response = asyncio.run(
        results.wait(
            ctx, first, results.WaitRequest("room", "shared", "message", "any", 5), progress
        )
    )
    assert response["outcome"] == "satisfied"
    assert "PRIVATE" not in str(response)


@pytest.mark.parametrize("fail_at", [0, 1])
def test_room_fanout_recovers_interruption(ctx, fake_claude, monkeypatch, fail_at):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids]
    for who in callers:
        rooms.join(ctx, who, "review")
    original = mailbox._write
    count = 0

    def interrupt(*args, **kwargs):
        nonlocal count
        if count == fail_at:
            msg = "interrupted"
            raise CcError(msg)
        count += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(mailbox, "_write", interrupt)
    with pytest.raises(CcError, match="interrupted"):
        mailbox.send(ctx, callers[0], "room:review", "hello")
    monkeypatch.setattr(mailbox, "_write", original)
    mailbox.retry(ctx, time.time())
    mailbox.retry(ctx, time.time())
    for target in ids[1:]:
        assert len(mailbox.read_messages(ctx, target)) == 1


def test_completed_room_plans_are_not_reconciled_again(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids[:2]]
    for who in callers:
        rooms.join(ctx, who, "review")
    for index in range(8):
        mailbox.send(ctx, callers[0], "room:review", f"message {index}")
    calls = []
    original = mailbox._reconcile

    def spy(ctx, uuid):
        calls.append(uuid)
        original(ctx, uuid)

    monkeypatch.setattr(mailbox, "_reconcile", spy)
    mailbox._reconcile_rooms(ctx)
    assert calls == []


@pytest.mark.parametrize("partial", [False, True])
def test_broken_room_recipient_does_not_block_unrelated_retry(
    ctx, fake_claude, monkeypatch, partial
):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[2] = replace(live[2], kind="interactive", pid=123)
    callers = [identity.Caller(key, "session", "env") for key in ids]
    for who in callers:
        rooms.join(ctx, who, "review")
    mailbox.send(ctx, callers[0], "room:review", "room message")
    if partial:
        (ctx.paths.state_dir / "crew" / "rooms" / "review.complete").unlink()
    notices = []
    monkeypatch.setattr(core, "send_message", pasted(lambda uuid, _text: notices.append(uuid)))
    live[2] = replace(live[2], kind="transcript", pid=None)
    mailbox.send(ctx, callers[0], ids[2], "queued message", "queue")
    live[2] = replace(live[2], kind="interactive", pid=123, status="idle")
    mailbox._path(ctx, ids[1]).write_text("corrupt\n")
    with pytest.raises(CcError, match=ids[1]):
        mailbox.retry(ctx, time.time())
    assert ids[2] in notices


@pytest.mark.parametrize("content", [b'{"id":', b"{}\n", b"bad\n"])
def test_invalid_room_completion_records_are_reported(ctx, content):
    path = ctx.paths.state_dir / "crew" / "rooms" / "review.complete"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    with pytest.raises(CcError, match="cannot read room completions"):
        mailbox._completed_plans(path)


@pytest.mark.parametrize("fail_at", [0, 1, 2])
def test_membership_audit_recovers(ctx, fake_claude, monkeypatch, fail_at):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    original = identity.append_audit_locked
    count = 0

    def interrupt(ctx, event):
        nonlocal count
        if event.get("kind") in ("room-create", "room-join", "room-leave"):
            if count == fail_at:
                msg = "interrupted"
                raise CcError(msg)
            count += 1
        return original(ctx, event)

    monkeypatch.setattr(identity, "append_audit_locked", interrupt)
    if fail_at == 2:
        rooms.join(ctx, who, "review")
    with pytest.raises(CcError, match="interrupted"):
        (rooms.leave if fail_at == 2 else rooms.join)(ctx, who, "review")
    monkeypatch.setattr(identity, "append_audit_locked", original)
    if fail_at < 2:
        rooms.join(ctx, who, "review")
    rooms.leave(ctx, who, "review")
    events = results.events(ctx, identity.Caller(None, "cli", "env"))["events"]
    assert [e["kind"] for e in events if str(e.get("kind", "")).startswith("room-")] == [
        "room-create",
        "room-join",
        "room-leave",
    ]


def test_lone_room_send_is_audited(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")
    sent = mailbox.send(ctx, who, "room:review", "hello")
    events = results.events(ctx, who)["events"]
    assert any(
        e.get("kind") == "mail" and e.get("room_msg_id") == sent["room_msg_id"] for e in events
    )


def test_room_send_audit_recovers(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    rooms.join(ctx, who, "review")
    original = identity.append_audit_locked

    def interrupt(ctx, event):
        if event.get("kind") == "mail":
            msg = "interrupted"
            raise CcError(msg)
        return original(ctx, event)

    monkeypatch.setattr(identity, "append_audit_locked", interrupt)
    with pytest.raises(CcError, match="interrupted"):
        mailbox.send(ctx, who, "room:review", "hello")
    monkeypatch.setattr(identity, "append_audit_locked", original)
    mailbox.retry(ctx, time.time())
    events = results.events(ctx, who)["events"]
    assert sum(e.get("kind") == "mail" and e.get("room") == "review" for e in events) == 1


def test_room_enumeration_errors(ctx, monkeypatch):
    def denied(self):
        msg = "denied"
        raise PermissionError(msg)

    monkeypatch.setattr("pathlib.Path.iterdir", denied)
    owner = identity.Caller(None, "cli", "env")
    for operation in (
        lambda: rooms.list_rooms(ctx, owner),
        lambda: rooms.empty_old(ctx),
        lambda: mailbox._recent_room_history(ctx, "x"),
    ):
        with pytest.raises(CcError, match="cannot list rooms"):
            operation()


def test_unknown_caller_cannot_send(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert refused("crew_send", to=ids[0], text="hello") == core.UNIDENTIFIED_CALLER
    with pytest.raises(CcError, match="caller identity"):
        mailbox.send(ctx, identity.Caller(None, "unknown", "env"), ids[0], "hello")
    assert (
        mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")["status"]
        == "delivered"
    )


def test_room_send_after_retry_does_not_duplicate(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    callers = [identity.Caller(key, "session", "env") for key in ids[:2]]
    for who in callers:
        rooms.join(ctx, who, "review")
    notices = []
    monkeypatch.setattr(core, "send_message", pasted(lambda *args: notices.append(args)))
    original = mailbox.keepalive.crew_delivery_lock
    triggered = False

    @contextmanager
    def delivery_lock(*args, **kwargs):
        nonlocal triggered
        if not triggered:
            triggered = True
            mailbox.retry(ctx, time.time())
        with original(*args, **kwargs):
            yield

    monkeypatch.setattr(mailbox.keepalive, "crew_delivery_lock", delivery_lock)
    mailbox.send(ctx, callers[0], "room:review", "hello")
    assert len(notices) == 1
