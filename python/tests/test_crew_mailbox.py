"""Durability, authorization and delivery of crew mail."""

import json
import multiprocessing
import time
from dataclasses import replace

import pytest
import time_machine
from inline_snapshot import snapshot
from typer.testing import CliRunner

from agent_sessions import cli, config, core, keepalive, sessions
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude, fixture_json
from tests.test_crew import record


def _append_many(ctx: core.Context, uuid: str) -> None:
    for i in range(20):
        with keepalive.crew_events_lock(ctx.paths):
            mailbox._write(
                ctx, uuid, {"kind": "status", "id": str(i), "at": "now", "status": "stored"}
            )


def setup_mail(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[core.Session], list[str]]:
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    live = core.read_sessions(ctx, include_all=True)[:3]
    ids = [row.session_id for row in live]
    for i, key in enumerate(ids):
        sessions.update(
            ctx.paths, key, lambda _, i=i: replace(record(ids[0] if i else None), name=f"node{i}")
        )
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "send_message", lambda *args, **kwargs: None)
    return live, ids


def test_lock_and_corruption(ctx: core.Context) -> None:
    key = "00000000-0000-4000-8000-000000000001"
    processes = [multiprocessing.Process(target=_append_many, args=(ctx, key)) for _ in range(4)]
    for process in processes:
        process.start()
    for process in processes:
        process.join()
        assert process.exitcode == 0
    assert len(mailbox._read(ctx, key)) == 80
    path = mailbox._path(ctx, key)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700
    with path.open("a") as stream:
        stream.write("broken\n")
    with pytest.raises(SourceUnreadableError):
        mailbox.inbox(ctx, key)


def test_send_read_retry_and_audit(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[1], "session", "env")

    def refuse(*args: object, **kwargs: object) -> None:
        msg = "gate refused"
        raise CcError(msg)

    monkeypatch.setattr(core, "send_message", refuse)
    result = mailbox.send(ctx, who, "parent", "hello")
    assert result["status"] == "pending"
    assert mailbox.inbox(ctx, ids[0])["messages"]
    assert not mailbox.inbox(ctx, ids[0])["messages"]
    monkeypatch.setattr(core, "send_message", lambda *args, **kwargs: None)
    live[0] = replace(live[0], kind="interactive", status="idle")
    mailbox.retry(ctx, time.time())
    records = mailbox._read(ctx, ids[0])
    assert [r.get("status") for r in records[1:]] == ["stored", "pending", "read", "delivered"]
    audit = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines()
    ]
    assert len(audit) == len(records)
    assert audit[0]["body_preview"] == "hello"
    assert "body" not in audit[0]


def test_stopped_scope_throttle_team(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    owner = identity.Caller(None, "cli", "env")
    parent = identity.Caller(ids[0], "session", "env")
    live[1] = replace(live[1], kind="transcript", pid=None)
    with pytest.raises(CcError, match=r'on_stopped="resume".*"queue"'):
        mailbox.send(ctx, parent, ids[1], "refuse")
    assert mailbox.send(ctx, parent, ids[1], "queue", "queue")["status"] == "pending"

    def resume(*args: object, **kwargs: object) -> None:
        live[1] = replace(live[1], kind="interactive", pid=1, status="idle")

    monkeypatch.setattr(core, "resume_session", resume)
    assert mailbox.send(ctx, parent, ids[1], "resume", "resume")["status"] == "delivered"
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, parent, ids[1], "resume")
    with pytest.raises(CcError, match="only descendants"):
        mailbox.send(ctx, identity.Caller(ids[1], "session", "env"), "parent", "x", "resume")
    result = mailbox.send(ctx, parent, "team", "broadcast")
    results = result["results"]
    assert isinstance(results, list)
    assert len(results) == 2
    assert len({row["id"][:8] for row in results}) == 1
    assert mailbox.send(ctx, owner, ids[0], "owner")["status"] == "delivered"


def test_notice_and_expiry(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    message: dict[str, object] = {"id": "12345678-rest", "from_name": "alice", "body": "hello"}
    assert mailbox._notice(message) == snapshot("[crew mail 12345678 from alice] hello")
    message["body"] = "first\nsecond"
    assert mailbox._notice(message) == snapshot(
        "[crew mail 12345678 from alice] first … (12 chars) — "
        'read it with crew_inbox(id="12345678")'
    )
    live[1] = replace(live[1], kind="transcript", pid=None)
    mailbox.send(ctx, identity.Caller(ids[0], "session", "env"), ids[1], "old", "queue")
    with time_machine.travel(time.time() + 86401):
        mailbox.retry(ctx, time.time())
    assert mailbox._read(ctx, ids[1])[-1]["detail"] == "expired"


def test_scope_and_rate_limit(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="other", crew=None))
    caller = identity.Caller(ids[1], "session", "env")
    with pytest.raises(CcError, match="access-request"):
        mailbox.send(ctx, caller, ids[2], "private")
    with pytest.raises(CcError, match="not managed"):
        mailbox.send(ctx, identity.Caller("unknown", "session", "env"), ids[0], "private")
    live[0] = replace(live[0], kind="interactive", status="idle")
    for i in range(30):
        mailbox.send(ctx, caller, ids[0], str(i))
    with pytest.raises(CcError, match="max_sends_per_minute"):
        mailbox.send(ctx, caller, ids[0], "one more")
    assert mailbox._read(ctx, ids[0])[-1]["status"] == "failed"


def test_controls_unicode_and_retry(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", lambda ctx, uuid, request: sent.append(request.text))
    who = identity.Caller(ids[0], "session", "env")
    body = "\x1b[201~\x15!command\u0085\u2028\u2029"
    sessions.update(ctx.paths, ids[0], lambda _: replace(record(), name="bad\x1b[201~"))
    mailbox.send(ctx, who, ids[1], body)
    assert "\x1b" not in sent[0]
    assert "\x15" not in sent[0]
    assert mailbox._messages(ctx, ids[1])[0]["body"] == body
    live[1] = replace(live[1], kind="transcript", pid=None)
    with pytest.raises(CcError, match="stopped"):
        mailbox.send(ctx, who, ids[1], "again")
    assert mailbox.send(ctx, who, ids[1], "again", "queue")["status"] == "pending"
    assert [m["delivery_status"] for m in mailbox._messages(ctx, ids[1])][-2:] == [
        "failed",
        "pending",
    ]
    with pytest.raises(CcError, match="stopped"):
        mailbox.send(ctx, who, ids[1], "resume again")
    monkeypatch.setattr(mailbox, "_resume", lambda *args: None)
    assert mailbox.send(ctx, who, ids[1], "resume again", "resume")["status"] == "delivered"


def test_resume_failure_and_corrupt_retry(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    live[2] = replace(live[2], kind="transcript", pid=None)

    def fail(*args: object, **kwargs: object) -> None:
        msg = "resume failed"
        raise CcError(msg)

    monkeypatch.setattr(mailbox, "_resume", fail)
    result = mailbox.send(ctx, who, ids[2], "hello", "resume")
    assert result["id"]
    assert result["status"] == "pending"
    assert result["detail"] == "resume failed"
    live[2] = replace(live[2], kind="interactive", pid=1, status="idle")
    mailbox._path(ctx, ids[1]).parent.mkdir(parents=True, exist_ok=True)
    mailbox._path(ctx, ids[1]).write_text("bad\n")
    with pytest.raises(SourceUnreadableError):
        mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[2])[-1]["status"] == "delivered"


def test_refusals_are_audited(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="other", crew=None))
    who = identity.Caller(ids[1], "session", "env")
    with pytest.raises(CcError, match="access-request"):
        mailbox.send(ctx, who, ids[2], "private")
    assert not mailbox._path(ctx, ids[2]).exists()
    events = (ctx.paths.state_dir / "crew" / "events.jsonl").read_text()
    assert ids[1] in events
    assert ids[2] in events
    assert "access-request" in events
    with pytest.raises(CcError, match="32 KiB"):
        mailbox.send(ctx, who, ids[0], "a" * 32769)
    with pytest.raises(CcError, match="only descendants"):
        mailbox.send(ctx, who, "parent", "test", "resume")
    events = (ctx.paths.state_dir / "crew" / "events.jsonl").read_text()
    assert "32 KiB" in events
    assert "only descendants" in events


def test_cli_positional_and_stdin(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["crew", "send", ids[0], "positional"]).exit_code == 0
    assert runner.invoke(cli.app, ["crew", "send", ids[0]], input="stdin").exit_code == 0
    assert (
        runner.invoke(cli.app, ["crew", "send", ids[0], "bad", "--on-stopped", "bad"]).exit_code
        != 0
    )
    assert "choose refuse" in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text()
    assert [m["body"] for m in mailbox._messages(ctx, ids[0])] == ["positional", "stdin"]


def test_configured_limit(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    ctx = replace(
        ctx,
        config=replace(ctx.config, crew=config.parse_config("[crew]\nmax_sends_per_minute=1").crew),
    )
    who = identity.Caller(None, "cli", "env")
    mailbox.send(ctx, who, ids[0], "one")
    with pytest.raises(CcError, match="max_sends_per_minute"):
        mailbox.send(ctx, who, ids[0], "two")
    with pytest.raises(config.ConfigError):
        config.parse_config("[crew]\nmax_sends_per_minute=0")


def test_broadcast_continues_after_failure(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._store

    def store(
        ctx: core.Context,
        records: dict[str, sessions.Record],
        uuid: str,
        message: dict[str, object],
    ) -> None:
        if uuid == ids[1]:
            msg = "storage failed"
            raise CcError(msg)
        original(ctx, records, uuid, message)

    monkeypatch.setattr(mailbox, "_store", store)
    result = mailbox.send(ctx, identity.Caller(ids[0], "session", "env"), "team", "broadcast")
    outcomes = result["results"]
    assert isinstance(outcomes, list)
    assert [row["status"] for row in outcomes] == ["failed", "delivered"]


def test_notice_boundaries() -> None:
    message: dict[str, object] = {"id": "12345678-rest", "from_name": "alice", "body": ""}
    header = "[crew mail 12345678 from alice] "
    message["body"] = "x" * (700 - len(header))
    assert mailbox._notice(message) == header + str(message["body"])
    message["body"] = "x" * (701 - len(header))
    assert mailbox._notice(message).startswith(header + "x" * 200 + " …")
    message["body"] = "y" * 201 + "\nnext"
    assert mailbox._notice(message).startswith(header + "y" * 200 + " …")


def test_retry_oldest_first_and_five_per_tick(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    live[1] = replace(live[1], kind="transcript", pid=None)
    for i in range(7):
        mailbox.send(ctx, who, ids[1], str(i), "queue")
    live[1] = replace(live[1], kind="interactive", pid=1, status="idle")
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", lambda ctx, uuid, request: sent.append(request.text))
    mailbox.retry(ctx, time.time())
    assert [text.rsplit(" ", 1)[-1] for text in sent] == list("01234")
    mailbox.retry(ctx, time.time())
    assert [text.rsplit(" ", 1)[-1] for text in sent] == list("0123456")


@pytest.mark.parametrize("status", ["dead", "failed"])
def test_dead_and_failed_recipients_queue(
    status: str, ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(
        live[1],
        kind="background",
        pid=None if status == "dead" else 1,
        raw_state="failed" if status == "failed" else "working",
    )
    assert live[1].state.value == status
    result = mailbox.send(ctx, identity.Caller(ids[0], "session", "env"), ids[1], "hello", "queue")
    assert result["status"] == "pending"


def test_owner_inbox_does_not_mark_read(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    result = CliRunner().invoke(cli.app, ["crew", "inbox", ids[0]])
    assert result.exit_code == 0
    assert len(json.loads(result.stdout)["messages"]) == 1
    assert mailbox.inbox(ctx, ids[0])["messages"]


def test_mail_mirror_refuses_corrupt_audit(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"incomplete":')
    with pytest.raises(CcError, match="unreadable"):
        mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    assert path.read_text() == '{"incomplete":'


def test_delivery_passes_through_real_send_gate(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    target = next(s for s in core.read_sessions(ctx, include_all=True) if s.name == "waiting-one")
    sessions.update(ctx.paths, target.session_id, lambda _: record())
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), target.session_id, "hello")
    assert result["status"] == "pending"
    assert "permission prompt" in str(result["detail"])
    assert fake_claude.typed() == b""
