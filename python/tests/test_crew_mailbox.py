"""Durability, authorization and delivery of crew mail."""

import json
import multiprocessing
import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest
import time_machine
from inline_snapshot import snapshot
from typer.testing import CliRunner

from agent_sessions import cli, config, core, keepalive, sessions
from agent_sessions.config import Account, Accounts
from agent_sessions.crew import identity, mailbox
from agent_sessions.errors import (
    CcError,
    NotConfirmedError,
    SourceUnreadableError,
    StartUnknownError,
)
from tests.conftest import FakeClaude, fixture_json, land, landing, pasted
from tests.test_core_new import record as live_record
from tests.test_crew import record
from tests.test_mcp import refused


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
    monkeypatch.setattr(core, "send_message", landing())
    return live, ids


@pytest.mark.parametrize("via", ["ppid", "env"])
def test_copied_conversation_cannot_send_or_read(ctx, fake_claude, monkeypatch, via):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    home = Account("home", "")
    other = Account("other", "/other")
    ctx = replace(ctx, config=replace(ctx.config, accounts=Accounts((home, other), "home")))
    live[1] = replace(live[1], account="other")
    who = identity.Caller(ids[1], "session", via, live[1] if via == "ppid" else None)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: who)
    monkeypatch.setattr(identity, "observe", lambda *args: (who, None))
    with pytest.raises(CcError, match="copied by hand"):
        mailbox.send(ctx, who, "parent", "hello")
    result = CliRunner().invoke(cli.app, ["crew", "inbox"])
    assert result.exit_code != 0
    assert "copied by hand" in result.output
    assert "copied by hand" in refused("crew_inbox")
    assert "copied by hand" in refused("crew_replies", session=ids[0])
    assert "copied by hand" in refused("crew_events")
    assert "copied by hand" in refused(
        "crew_wait", kind="session", id=ids[0], until="idle", timeout_s=1
    )


@pytest.mark.parametrize("retry", [False, True])
def test_copied_recipient_is_never_delivered(ctx, fake_claude, monkeypatch, retry):
    real_send = core.send_message
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    home = Account("home", "")
    other = Account("other", "/other")
    ctx = replace(ctx, config=replace(ctx.config, accounts=Accounts((home, other), "home")))
    live[0] = replace(live[0], account="other")
    monkeypatch.setattr(core, "send_message", real_send)
    if retry:
        live[0] = replace(live[0], kind="transcript", pid=None)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello", "queue")
    if retry:
        live[0] = replace(live[0], kind="interactive", pid=1, status="idle")
        mailbox.retry(ctx, time.time())
    message = mailbox._messages(ctx, ids[0])[0]
    assert message["delivery_status"] == "pending"
    assert "copied by hand" in str(message["detail"])
    assert result["status"] == "pending"
    assert fake_claude.typed() == b""


def test_stored_record_append_failure_reports_message_id(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._append

    def fail(path, record):
        if record.get("status") == "stored":
            msg = "disk full"
            raise OSError(msg)
        original(path, record)

    monkeypatch.setattr(mailbox, "_append", fail)
    with pytest.raises(CcError, match="disk full") as error:
        mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    records = mailbox._read(ctx, ids[0])
    assert len(records) == 1
    assert str(records[0]["id"]) in str(error.value)
    assert "inspect mailbox" in str(error.value)


def test_delivery_status_failure_returns_stored_id(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._status

    def fail(ctx, uuid, key, status, detail=""):
        if status == "delivered":
            msg = "disk full"
            raise CcError(msg)
        original(ctx, uuid, key, status, detail)

    monkeypatch.setattr(mailbox, "_status", fail)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    assert result["status"] == "stored"
    assert "disk full" in str(result["detail"])
    assert mailbox._messages(ctx, ids[0])[0]["id"] == result["id"]


def test_caller_status_change_keeps_identity(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[1], "session", "ppid", live[1])
    live[1] = replace(live[1], status="busy", name="renamed")
    assert mailbox.send(ctx, who, "parent", "hello")["to"] == ids[0]


def test_stored_status_audit_failure_returns_id_and_reconciles(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._audit

    def fail(ctx, record):
        if record.get("status") == "stored":
            msg = "audit unavailable"
            raise OSError(msg)
        original(ctx, record)

    monkeypatch.setattr(mailbox, "_audit", fail)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    assert result["status"] == "stored"
    assert "audit unavailable" in str(result["detail"])
    assert mailbox._messages(ctx, ids[0])[0]["id"] == result["id"]
    monkeypatch.setattr(mailbox, "_audit", original)
    mailbox.retry(ctx, time.time())
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert any(
        event.get("id") == result["id"] and event.get("status") == "stored" for event in events
    )
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


@pytest.mark.parametrize("failure", ["invalid", "listing"])
def test_cli_send_identity_failure_audited(ctx, monkeypatch, failure):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setenv(
        "CLAUDE_CODE_SESSION_ID",
        "invalid" if failure == "invalid" else "00000000-0000-4000-8000-000000000999",
    )
    if failure == "listing":

        def fail(*args, **kwargs):
            msg = "listing unavailable"
            raise CcError(msg)

        monkeypatch.setattr(core, "read_sessions", fail)
    result = CliRunner().invoke(cli.app, ["crew", "send", "parent", "hello"])
    assert result.exit_code != 0
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["record_kind"] == "failure"
    assert event["from"] == "unknown"
    assert event["detail"] in result.output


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
    monkeypatch.setattr(core, "send_message", landing())
    live[0] = replace(live[0], kind="interactive", status="idle")
    mailbox.retry(ctx, time.time())
    records = mailbox._read(ctx, ids[0])
    assert [r.get("status") for r in records[1:]] == ["stored", "pending", "pending", "read"]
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

    monkeypatch.setattr(core, "_resume_start", resume)
    monkeypatch.setattr(core, "_resume_finish", lambda *args: None)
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

    def uncertain(*args, **kwargs):
        msg = "unconfirmed"
        raise NotConfirmedError(msg)

    monkeypatch.setattr(core, "send_message", uncertain)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "attempted")
    with time_machine.travel(time.time() + 86401):
        mailbox.retry(ctx, time.time())
    assert mailbox._read(ctx, ids[1])[-1]["detail"] == "expired"
    assert mailbox._read(ctx, ids[0])[-1]["detail"] == "expired"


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
    monkeypatch.setattr(core, "send_message", landing(sent))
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
    assert result["detail"] == "resume refused: resume failed"
    live[2] = replace(live[2], kind="interactive", pid=1, status="idle")
    mailbox._path(ctx, ids[1]).parent.mkdir(parents=True, exist_ok=True)
    mailbox._path(ctx, ids[1]).write_text("bad\n")
    with pytest.raises(SourceUnreadableError):
        mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[2])[-1]["status"] == "delivered"


def test_a_resume_that_cannot_tell_leaves_the_message_unsent_and_it_is_delivered_once(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real files: cannot tell, reload, the recipient becomes idle, delivered once."""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    live[2] = replace(live[2], kind="transcript", pid=None)

    def unknown(*args: object, **kwargs: object) -> None:
        msg = "START UNKNOWN: not sure"
        raise StartUnknownError(msg)

    monkeypatch.setattr(mailbox, "_resume", unknown)
    result = mailbox.send(ctx, who, ids[2], "hello", "resume")
    assert result["status"] == "pending"
    (message,) = mailbox._messages(ctx, ids[2])  # reloaded from the file
    assert "attempt_at" not in message  # never typed: nothing says it was pasted
    live[2] = replace(live[2], kind="interactive", pid=1, status="idle")
    mailbox.retry(ctx, time.time())
    mailbox.retry(ctx, time.time())
    (message,) = mailbox._messages(ctx, ids[2])
    assert message["delivery_status"] == "delivered"
    delivered = [r for r in mailbox._read(ctx, ids[2]) if r.get("status") == "delivered"]
    assert len(delivered) == 1


def test_failed_resume_retries_while_recipient_stays_stopped(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[2] = replace(live[2], kind="transcript", pid=None)
    attempts = []

    def resume(*args):
        attempts.append(True)
        if len(attempts) == 1:
            msg = "resume failed"
            raise CcError(msg)

    monkeypatch.setattr(mailbox, "_resume", resume)
    result = mailbox.send(ctx, identity.Caller(ids[0], "session", "env"), ids[2], "hello", "resume")
    assert result["status"] == "pending"
    mailbox.retry(ctx, time.time())
    assert len(attempts) == 2
    assert mailbox._messages(ctx, ids[2])[-1]["delivery_status"] == "delivered"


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
        who: identity.Caller | None = None,
    ) -> str:
        if uuid == ids[1]:
            msg = "storage failed"
            raise CcError(msg)
        return original(ctx, records, uuid, message, who)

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
    monkeypatch.setattr(core, "send_message", landing(sent))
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


@pytest.mark.parametrize("policy", ["refuse", "resume"])
def test_a_recipient_still_starting_is_neither_refused_nor_resumed(
    policy: Literal["refuse", "resume"],
    ctx: core.Context,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """https://github.com/code-is-magic/agent-sessions/issues/182"""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    now_ms = int(time.time() * 1000)
    idle = live[1]
    live[1] = replace(idle, kind="background", pid=None, raw_state="working", started_at_ms=now_ms)

    def no_process(*_args: object) -> None:
        msg = "no live session"
        raise CcError(msg)

    def resumed(*_args: object) -> None:
        pytest.fail("a starting session was resumed")

    monkeypatch.setattr(core, "send_message", no_process)
    monkeypatch.setattr(core, "crew_send_resume", resumed)
    caller = identity.Caller(None, "cli", "env")
    result = mailbox.send(ctx, caller, ids[1], "hello", policy)
    assert result["status"] == "pending"
    mailbox.retry(ctx, time.time())  # still starting: left alone
    live[1] = idle
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    assert len(sent) == 1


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
    assert mailbox._read(ctx, ids[0]) == []
    path.write_text("")
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "recovered")
    assert len(mailbox._read(ctx, ids[0])) == len(path.read_text().splitlines())


def test_missing_newline_refuses_send_and_inbox(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "first")
    path = mailbox._path(ctx, ids[0])
    content = path.read_text().rstrip("\n")
    path.write_text(content)
    with pytest.raises(SourceUnreadableError):
        mailbox.inbox(ctx, ids[0])
    with pytest.raises(SourceUnreadableError):
        mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "second")
    assert path.read_text() == content


def test_interrupted_mirror_and_delivery_recover(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._audit

    def interrupt(*args: object, **kwargs: object) -> None:
        msg = "interrupted"
        raise OSError(msg)

    monkeypatch.setattr(mailbox, "_audit", interrupt)
    with pytest.raises(CcError, match="interrupted"):
        mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "recover")
    monkeypatch.setattr(mailbox, "_audit", original)
    mailbox.retry(ctx, time.time())
    records = mailbox._read(ctx, ids[0])
    assert records[-1]["status"] == "delivered"
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines()
    ]
    assert sum(event.get("record_kind") == "message" for event in events) == 1


def test_interrupted_gate_recovers_stored_intent(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(None, "cli", "env")

    def interrupt(*args: object, **kwargs: object) -> None:
        msg = "process stopped"
        raise RuntimeError(msg)

    monkeypatch.setattr(core, "send_message", interrupt)
    with pytest.raises(RuntimeError, match="process stopped"):
        mailbox.send(ctx, who, ids[0], "recover gate", "queue")
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"
    live[0] = replace(live[0], kind="transcript", pid=None)
    mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"
    live[0] = replace(live[0], kind="interactive", pid=1, status="idle")
    delivered: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(delivered))
    mailbox.retry(ctx, time.time())
    assert not delivered
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"


def test_interrupted_throttle_does_not_deliver(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(None, "cli", "env")
    mailbox.send(ctx, who, ids[0], "duplicate")
    original = mailbox._status

    def interrupt(*args: object, **kwargs: object) -> None:
        msg = "interrupted"
        raise RuntimeError(msg)

    monkeypatch.setattr(mailbox, "_status", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        mailbox.send(ctx, who, ids[0], "duplicate")
    monkeypatch.setattr(mailbox, "_status", original)
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    assert not sent
    assert mailbox._messages(ctx, ids[0])[-1]["delivery_status"] == "failed"


def test_cli_session_identity_and_scope(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="outsider", crew=None))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ids[1])
    monkeypatch.setattr(identity.os, "getppid", lambda: -1)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["crew", "send", ids[2], "no"]).exit_code != 0
    assert (
        runner.invoke(cli.app, ["crew", "send", "parent", "no", "--on-stopped", "resume"]).exit_code
        != 0
    )
    assert runner.invoke(cli.app, ["crew", "inbox", ids[0]]).exit_code != 0
    assert runner.invoke(cli.app, ["crew", "send", "parent", "yes"]).exit_code == 0
    assert mailbox._messages(ctx, ids[0])[0]["from"] == ids[1]


@pytest.mark.parametrize("env", ["", "00000000-0000-4000-8000-000000000999"])
def test_cli_refuses_identity_listing_failure(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    if env:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env)
    else:
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    def fail(*args: object, **kwargs: object) -> list[core.Session]:
        msg = "account unreadable"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core, "read_sessions", fail)
    runner = CliRunner()
    for args in (
        ["crew", "send", "target", "body"],
        ["crew", "inbox", "target"],
        ["crew", "spawn", "work", "--perm", "danger"],
    ):
        result = runner.invoke(cli.app, args)
        assert result.exit_code != 0
        assert "cannot establish caller identity" in result.output


def test_notice_escaped_boundaries() -> None:
    message: dict[str, object] = {
        "id": "12345678-rest",
        "from_name": "x" * 2000,
        "body": "\t" * 200,
    }
    notice = mailbox._notice(message)
    assert len(notice) <= 700
    assert len(notice.split("] ", 1)[1].split(" …", 1)[0]) <= 200
    for separator in ("\u0085", "\u2028", "\u2029"):
        message["from_name"] = "sender" + separator
        message["body"] = "first" + separator + "second"
        notice = mailbox._notice(message)
        assert separator not in notice
        assert "first …" in notice


def test_short_id_and_name_alias(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    row = live[0]
    assert row.id
    owner = identity.Caller(None, "cli", "env")
    assert mailbox.send(ctx, owner, row.id, "short")["to"] == ids[0]
    assert mailbox.send(ctx, owner, "node0", "alias")["to"] == ids[0]
    live.append(replace(row, id="eeeeeeee", pid=None))
    assert mailbox.send(ctx, owner, "eeeeeeee", "old job")["to"] == ids[0]
    result = CliRunner().invoke(cli.app, ["crew", "inbox", row.id])
    assert result.exit_code == 0
    assert len(json.loads(result.stdout)["messages"]) == 3
    assert CliRunner().invoke(cli.app, ["crew", "inbox", "eeeeeeee"]).exit_code == 0


def test_delivery_passes_through_real_send_gate(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    target = next(s for s in core.read_sessions(ctx, include_all=True) if s.name == "waiting-one")
    sessions.update(ctx.paths, target.session_id, lambda _: record())
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), target.session_id, "hello")
    assert result["status"] == "pending"
    assert "permission prompt" in str(result["detail"])
    assert fake_claude.typed() == b""


def test_unreadable_attachment_state_leaves_mail_pending(ctx, fake_claude, monkeypatch):
    fake_claude.agents(fixture_json("agents_live.json"))
    fake_claude.agents(fixture_json("agents_live.json"), include_all=True)
    target = next(
        s
        for s in core.read_sessions(ctx, include_all=True)
        if s.background and s.state is core.State.IDLE
    )
    sessions.update(ctx.paths, target.session_id, lambda _: record())
    fake_claude.tools.remove("ps")
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), target.session_id, "hello")
    assert result["status"] == "pending"
    assert "ps" in str(result["detail"])
    assert fake_claude.typed() == b""


def test_send_and_retry_serialize_delivery(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    retry_waiting = threading.Event()
    attempts: list[str] = []
    delivery_lock = keepalive.crew_delivery_lock

    @contextmanager
    def observed_lock(paths: config.Paths, uuid: str, *, wait: float = 130) -> Generator[None]:
        if threading.current_thread().name == "mail-retry":
            retry_waiting.set()
        with delivery_lock(paths, uuid, wait=wait):
            yield

    monkeypatch.setattr(keepalive, "crew_delivery_lock", observed_lock)

    def deliver(ctx: core.Context, uuid: str, request: core.SendRequest) -> core.SendResult:
        attempts.append(request.text)
        entered.set()
        assert release.wait(5)
        return landing()(ctx, uuid, request)

    monkeypatch.setattr(core, "send_message", deliver)
    sender = threading.Thread(
        target=mailbox.send, args=(ctx, identity.Caller(None, "cli", "env"), ids[0], "once")
    )
    sender.start()
    assert entered.wait(5)

    def retry_once() -> None:
        with suppress(CcError):  # The sender may still hold the delivery lock.
            mailbox.retry(ctx, time.time())

    retry = threading.Thread(target=retry_once, name="mail-retry")
    retry.start()
    assert retry_waiting.wait(5)
    release.set()
    sender.join(10)
    retry.join(10)
    assert not sender.is_alive()
    assert not retry.is_alive()
    assert len(attempts) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def test_retry_defers_stored_for_waiting_and_budget(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(None, "cli", "env")

    live[0] = replace(live[0], kind="transcript", pid=None)
    for i in range(7):
        mailbox.send(ctx, who, ids[0], str(i), "queue")
    live[0] = replace(live[0], kind="interactive", status="waiting")
    mailbox.retry(ctx, time.time())
    assert all(m["delivery_status"] == "pending" for m in mailbox._messages(ctx, ids[0]))
    live[0] = replace(live[0], kind="interactive", status="idle")
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    assert len(sent) == 5
    assert [m["delivery_status"] for m in mailbox._messages(ctx, ids[0])] == [
        *(["delivered"] * 5),
        "pending",
        "pending",
    ]
    mailbox.retry(ctx, time.time())
    assert len(sent) == 7


def test_cli_inbox_defaults_to_session_and_never_marks_read(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[1], "hello")
    monkeypatch.setattr(identity, "caller", lambda ctx: identity.Caller(ids[1], "session", "env"))
    runner = CliRunner()
    for args in (["crew", "inbox"], ["crew", "inbox", ids[1]]):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0
        assert len(json.loads(result.stdout)["messages"]) == 1
    assert mailbox.inbox(ctx, ids[1])["messages"]
    monkeypatch.setattr(identity, "caller", lambda ctx: identity.Caller(None, "cli", "env"))
    assert "specify a session" in runner.invoke(cli.app, ["crew", "inbox"]).output


@pytest.mark.parametrize("failure", ["mkdir", "open"])
def test_delivery_lock_errors_are_actionable(
    ctx: core.Context, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    delivery = ctx.paths.state_dir / "crew" / "delivery"
    original_mkdir = Path.mkdir
    original_open = keepalive.os.open

    def mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if failure == "mkdir" and path == delivery:
            msg = "denied"
            raise PermissionError(msg)
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def open_lock(path: str | bytes | Path, flags: int, mode: int = 0o777) -> int:
        if failure == "open" and Path(keepalive.os.fsdecode(path)).parent == delivery:
            msg = "denied"
            raise PermissionError(msg)
        return original_open(path, flags, mode)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(keepalive.os, "open", open_lock)
    with (
        pytest.raises(CcError, match="repair permissions and retry"),
        keepalive.crew_delivery_lock(ctx.paths, "recipient"),
    ):
        pass


def test_retry_skips_locked_recipient_and_secures_paths(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    owner = identity.Caller(None, "cli", "env")
    for i in (0, 1):
        live[i] = replace(live[i], kind="transcript", pid=None)
        mailbox.send(ctx, owner, ids[i], f"queued {i}", "queue")
        live[i] = replace(live[i], kind="interactive", pid=1, status="idle")
    crew = ctx.paths.state_dir / "crew"
    delivery = crew / "delivery"
    lock = delivery / f"{ids[0]}.lock"
    for path in (crew, delivery, lock):
        path.chmod(0o777)
    with (
        keepalive.crew_delivery_lock(ctx.paths, ids[0]),
        pytest.raises(CcError, match="locked by another cc process"),
    ):
        mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"
    assert mailbox._messages(ctx, ids[1])[0]["delivery_status"] == "delivered"
    assert crew.stat().st_mode & 0o777 == 0o700
    assert delivery.stat().st_mode & 0o777 == 0o700
    assert lock.stat().st_mode & 0o777 == 0o600
    assert (delivery / f"{ids[1]}.lock").stat().st_mode & 0o777 == 0o600


def test_reconcile_accepts_legacy_audit_and_adds_session_to_new_status(ctx):
    uuid = "00000000-0000-4000-8000-000000000001"
    record: dict[str, object] = {"kind": "status", "id": "old", "at": "now", "status": "stored"}
    mailbox._append(mailbox._path(ctx, uuid), record)
    audit_path = ctx.paths.state_dir / "crew" / "events.jsonl"
    mailbox._append(audit_path, mailbox._audit_record(record))
    with keepalive.crew_events_lock(ctx.paths):
        mailbox._status(ctx, uuid, "new", "stored")
    events = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert len(events) == 2
    assert events[1]["session"] == uuid


def test_unconfirmed_notice_is_observed_without_repaste(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = []

    def uncertain(ctx, uuid, request):
        typed.append(request.text)
        msg = "could not confirm acceptance"
        raise NotConfirmedError(msg)

    monkeypatch.setattr(core, "send_message", uncertain)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "once")
    assert result["status"] == "pending"
    for _ in range(3):
        mailbox.retry(ctx, time.time())
    assert len(typed) == 1
    message = mailbox._messages(ctx, ids[0])[0]
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"type": "user", "timestamp": mailbox._now(), "message": {"content": typed[0]}})
        + "\n"
    )
    mailbox.retry(ctx, time.time())
    assert len(typed) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"
    assert message["id"] == result["id"]


def test_legacy_post_paste_capture_failure_is_reconciled(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="transcript", pid=None)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "legacy", "queue")
    mailbox._status(ctx, ids[0], str(result["id"]), "pending", "tmux capture failed")
    live[0] = replace(live[0], kind="interactive", pid=1, status="idle")
    sent = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    assert not sent
    message = mailbox._messages(ctx, ids[0])[0]
    assert message["attempt_at"] == message["at"]
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": mailbox._now(),
                "message": {"content": mailbox._notice(message)},
            }
        )
        + "\n"
    )
    mailbox.retry(ctx, time.time())
    assert not sent
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def test_legacy_queued_system_notice_is_delivered_after_upgrade(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    notice: dict[str, object] = {
        "kind": "message",
        "id": "approval",
        "at": mailbox._now(),
        "from": "cc",
        "from_name": "cc",
        "to": ids[0],
        "body": "approval needed",
    }
    with keepalive.crew_events_lock(ctx.paths):
        mailbox._write(ctx, ids[0], notice)
        mailbox._status(ctx, ids[0], "approval", "pending")
    sent = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    mailbox.retry(ctx, time.time())
    assert len(sent) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def test_bad_attempt_timestamp_does_not_stop_other_recipients(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for i in (0, 1):
        live[i] = replace(live[i], kind="transcript", pid=None)
        result = mailbox.send(
            ctx, identity.Caller(None, "cli", "env"), ids[i], f"mail {i}", "queue"
        )
        live[i] = replace(live[i], kind="interactive", pid=1, status="idle")
        if i == 0:
            mailbox._write(
                ctx,
                ids[0],
                {
                    "kind": "status",
                    "id": result["id"],
                    "at": "bad",
                    "status": "pending",
                    "detail": "delivery attempt started",
                },
            )
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    sent = []
    monkeypatch.setattr(core, "send_message", pasted(lambda uuid, _text: sent.append(uuid)))
    with pytest.raises(SourceUnreadableError, match="attempt timestamp"):
        mailbox.retry(ctx, time.time())
    assert sent == [ids[1]]


def test_transcript_confirmation_ignores_old_and_non_user_rows(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)

    def uncertain(*args, **kwargs):
        msg = "could not confirm"
        raise NotConfirmedError(msg)

    monkeypatch.setattr(core, "send_message", uncertain)
    mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    message = mailbox._messages(ctx, ids[0])[0]
    notice = mailbox._notice(message)
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        "not json",
        json.dumps(
            {"type": "assistant", "timestamp": mailbox._now(), "message": {"content": notice}}
        ),
        json.dumps(
            {"type": "user", "timestamp": "2000-01-01T00:00:00Z", "message": {"content": notice}}
        ),
        json.dumps(
            {
                "type": "user",
                "timestamp": mailbox._now(),
                "message": {"content": [{"type": "tool_result", "content": notice}]},
            }
        ),
    ]
    path.write_text("\n".join(rows) + "\n")
    mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": mailbox._now(),
                    "message": {"content": [{"type": "text", "text": notice}]},
                }
            )
            + "\n"
        )
    mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def test_transcript_confirmation_rejects_ambiguous_recipient(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    with pytest.raises(CcError, match="recipient is not managed"):
        mailbox._observed(
            ctx, "00000000-0000-4000-8000-000000000999", {"attempt_at": mailbox._now()}
        )
    for project in ("one", "two"):
        path = ctx.paths.projects_dir / project / f"{ids[0]}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    with pytest.raises(CcError, match="multiple transcripts"):
        mailbox._observed(ctx, ids[0], {"attempt_at": mailbox._now()})


def test_delivered_status_survives_later_pending_record(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "hello")
    mailbox._status(ctx, ids[0], str(result["id"]), "pending", "old retry")
    sent = []
    monkeypatch.setattr(core, "send_message", landing(sent))
    mailbox.retry(ctx, time.time())
    assert not sent
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def _stopped_child(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[core.Session], list[str], list[str]]:
    """ids[2] is ids[0]'s stopped child; resuming it records the uuid and makes it idle."""
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[2] = replace(live[2], kind="transcript", pid=None)
    resumed: list[str] = []

    def resume(ctx: core.Context, ref: str, *args: object, **kwargs: object) -> None:
        resumed.append(ref)
        live[2] = replace(live[2], kind="interactive", pid=1, status="idle")

    monkeypatch.setattr(core, "_resume_start", resume)
    monkeypatch.setattr(core, "_resume_finish", lambda *args: None)
    monkeypatch.setattr(core, "resume_session", resume)  # the path before issue 133's fix
    return live, ids, resumed


def test_crew_send_resume_rechecks_scope_under_the_lifecycle_lock(ctx, fake_claude, monkeypatch):
    """https://github.com/code-is-magic/agent-sessions/issues/133: the target leaves the
    caller's crew while the send waits for the lock: the resume is refused, the mail kept."""
    _, ids, resumed = _stopped_child(ctx, fake_claude, monkeypatch)
    waiting = threading.Event()
    real_flock = keepalive.fcntl.flock

    def contended(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            waiting.set()  # the sender tried the lock and found it held
            raise

    monkeypatch.setattr(keepalive.fcntl, "flock", contended)
    results: list[dict[str, object]] = []
    who = identity.Caller(ids[0], "session", "env")
    worker = threading.Thread(
        target=lambda: results.append(mailbox.send(ctx, who, ids[2], "wake", "resume"))
    )
    with keepalive.crew_lifecycle_lock(ctx.paths):
        worker.start()
        waiting.wait(5)
        sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="node2"))
    worker.join(10)
    assert not worker.is_alive()
    assert resumed == []
    assert waiting.is_set()
    assert results[0]["status"] == "pending"
    assert results[0]["detail"] == f"resume refused: {mailbox.RESUME_SCOPE}"
    mailbox.retry(ctx, time.time())  # the supervisor's retry is refused the same way
    assert resumed == []
    assert mailbox._messages(ctx, ids[2])[-1]["delivery_status"] == "pending"


def test_crew_send_resume_releases_the_lock_before_the_finish(ctx, fake_claude, monkeypatch):
    _, ids, resumed = _stopped_child(ctx, fake_claude, monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def slow_finish(*args: object) -> None:
        entered.set()
        release.wait(10)

    monkeypatch.setattr(core, "_resume_finish", slow_finish)
    who = identity.Caller(ids[0], "session", "env")
    worker = threading.Thread(target=lambda: mailbox.send(ctx, who, ids[2], "wake", "resume"))
    worker.start()
    try:
        assert entered.wait(5)
        with keepalive.crew_lifecycle_lock(ctx.paths, wait=0.5):
            pass
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert resumed == [ids[2]]
    assert mailbox._messages(ctx, ids[2])[-1]["delivery_status"] == "delivered"


@pytest.mark.parametrize(
    ("stopped", "on_stopped", "status"),
    [(False, "resume", "delivered"), (False, "refuse", "delivered"), (True, "queue", "pending")],
)
def test_crew_send_without_a_resume_never_takes_the_lifecycle_lock(
    ctx, fake_claude, monkeypatch, stopped, on_stopped, status
):
    live, ids, resumed = _stopped_child(ctx, fake_claude, monkeypatch)
    if not stopped:
        live[2] = replace(live[2], kind="interactive", pid=1, status="idle")
    who = identity.Caller(ids[0], "session", "env")
    with keepalive.crew_lifecycle_lock(ctx.paths):  # a send that needed it would time out
        result = mailbox.send(ctx, who, ids[2], "hello", on_stopped)
    assert result["status"] == status
    assert resumed == []


def test_crew_send_refuse_to_a_stopped_target_is_unchanged(ctx, fake_claude, monkeypatch):
    _, ids, resumed = _stopped_child(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    with pytest.raises(CcError, match=r'on_stopped="resume".*"queue"'):
        mailbox.send(ctx, who, ids[2], "hello")
    assert resumed == []


def test_corrupt_third_party_mailbox_does_not_block_a_send(ctx, fake_claude, monkeypatch):
    """https://github.com/code-is-magic/agent-sessions/issues/107"""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    mailbox._path(ctx, ids[2]).parent.mkdir(parents=True, exist_ok=True)
    mailbox._path(ctx, ids[2]).write_text("not json\n")
    who = identity.Caller(None, "cli", "env")
    mailbox.send(ctx, who, ids[0], "hello")
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, who, ids[0], "hello")
    throttle = mailbox._throttle_path(ctx, "cli")
    assert throttle.stat().st_mode & 0o777 == 0o600
    assert throttle.parent.stat().st_mode & 0o777 == 0o700


def test_refused_stopped_send_can_be_repeated_and_a_corrupt_throttle_refuses(
    ctx, fake_claude, monkeypatch
):
    _, ids, _ = _stopped_child(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    for _ in range(2):
        with pytest.raises(CcError, match="is stopped"):
            mailbox.send(ctx, who, ids[2], "hello")
    path = mailbox._throttle_path(ctx, ids[0])
    assert len(mailbox._throttle_recent(ctx, ids[0])) == 2
    path.write_text(path.read_text() + "garbage\n")
    with pytest.raises(SourceUnreadableError):
        mailbox._throttle_recent(ctx, ids[0])


def _unconfirmed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    typed: list[str] = []

    def uncertain(ctx, uuid, request):
        typed.append(request.text)
        msg = "could not confirm acceptance"
        raise NotConfirmedError(msg)

    monkeypatch.setattr(core, "send_message", uncertain)
    return typed


def _queue_screen(text: str) -> list[str]:
    rule = "\u2500" * 80
    return [
        "\u23fa Running 1 shell command\u2026",
        "\u2736 Thinking\u2026 (14s \u00b7 \u2193 120 tokens)",
        f"  {text}  (queued, sends when the turn ends)",
        rule,
        "\u276f",
        rule,
    ]


def test_unconfirmed_notice_shown_only_on_the_screen_stays_pending_with_one_paste(
    ctx, fake_claude, monkeypatch
):
    """https://github.com/code-is-magic/agent-sessions/issues/122

    The screen is never delivery evidence: a draft, a quote or echoed output can look queued.
    """
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = _unconfirmed(monkeypatch)
    monkeypatch.setattr(
        core, "peek", lambda *args, **kwargs: SimpleNamespace(rows=_queue_screen(typed[0]))
    )
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "once")
    assert result["status"] == "pending"
    mailbox.retry(ctx, time.time())
    assert len(typed) == 1


def _rule() -> str:
    return "─" * 80


@pytest.mark.parametrize(
    "shape", ["draft", "draft-continuation", "quote", "echo", "echo-above-output", "label-in-body"]
)
def test_notice_text_that_is_not_in_the_queue_never_confirms_delivery(
    ctx, fake_claude, monkeypatch, shape
):
    """A draft, a quote or echoed output carrying the notice is not proof it was submitted."""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = _unconfirmed(monkeypatch)

    def rows(*args, **kwargs):
        notice = typed[0]
        match shape:
            case "draft":
                body = ["\u23fa working\u2026 (3s)", _rule(), f"\u276f {notice}", _rule()]
            case "quote":
                body = [f"> {notice}  (queued earlier)", _rule(), "\u276f", _rule()]
            case "draft-continuation":
                body = [
                    "\u23fa working\u2026 (3s)",
                    _rule(),
                    "\u276f first line",
                    f"{notice}  (queued, sends when the turn ends)",
                    _rule(),
                ]
            case "echo":
                body = [f"\u23fa the notice said {notice}", _rule(), "\u276f", _rule()]
            case "echo-above-output":
                body = [
                    f"{notice}  (queued, sends when the turn ends)",
                    "\u23fa more output",
                    _rule(),
                    "\u276f",
                    _rule(),
                ]
            case "label-in-body":
                body = [f"{notice[:-1]} (queued, x) tail]", _rule(), "\u276f", _rule()]
            case _:
                body = [f"  {notice}", "", "(queued, later)", _rule(), "\u276f", _rule()]
        return SimpleNamespace(rows=body)

    monkeypatch.setattr(core, "peek", rows)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "once")
    assert result["status"] == "pending"
    mailbox.retry(ctx, time.time())
    assert len(typed) == 1  # never pasted again


@pytest.mark.parametrize("shape", ["quoted", "prefixed", "other-id"])
def test_transcript_rows_that_are_not_the_notice_never_confirm_delivery(
    ctx, fake_claude, monkeypatch, shape
):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = _unconfirmed(monkeypatch)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "later")
    assert result["status"] == "pending"
    notice = typed[0]
    text = {
        "quoted": f"please look at this: {notice}",
        "prefixed": f"{notice} and then some more words",
        "other-id": notice.replace("[crew mail ", "[crew mail 0", 1),
    }[shape]
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "user", "timestamp": mailbox._now(), "message": {"content": text}}
    path.write_text(json.dumps(row) + "\n")
    mailbox.retry(ctx, time.time())
    assert len(typed) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"


def test_unconfirmed_notice_is_delivered_when_the_busy_turn_ends(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = _unconfirmed(monkeypatch)
    result = mailbox.send(ctx, identity.Caller(None, "cli", "env"), ids[0], "later")
    assert result["status"] == "pending"
    path = ctx.paths.projects_dir / "project" / f"{ids[0]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "queue-operation", "timestamp": mailbox._now(), "content": typed[0]}
    path.write_text(json.dumps(row) + "\n")
    mailbox.retry(ctx, time.time())
    assert len(typed) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


def test_a_send_confirmed_by_the_screen_alone_stays_pending(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    """Output that echoes the notice and "queued" passes the send gate; it proves no delivery.

    https://github.com/code-is-magic/agent-sessions/issues/169
    """
    uuid = "00000000-0000-4000-8000-00000000000b"
    row = live_record("busy-one", id="0b0b0b0b", sessionId=uuid, status="busy", state="working")
    fake_claude.agents([row])
    fake_claude.agents([row], include_all=True)
    fake_claude.screen("0b0b0b0b", "real_midturn_bash", after="queued")
    sessions.update(ctx.paths, uuid, lambda _: record())
    result = mailbox.send(ctx, _cli_who(), uuid, "hello")
    assert result["status"] == "pending"
    assert "not seen in the recipient's transcript" in str(result["detail"])
    assert "do not resend" in str(result["detail"])
    typed = fake_claude.typed()
    assert typed.count(b"hello") == 1
    mailbox.retry(ctx, time.time())
    assert fake_claude.typed() == typed  # at most one paste
    assert mailbox._messages(ctx, uuid)[0]["delivery_status"] == "pending"
    land(ctx, uuid, mailbox._notice(mailbox._messages(ctx, uuid)[0]), "queue-operation")
    mailbox.retry(ctx, time.time())
    assert fake_claude.typed() == typed
    assert mailbox._messages(ctx, uuid)[0]["delivery_status"] == "delivered"


def test_the_sender_hears_that_a_terminal_was_attached(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _cli_who()
    monkeypatch.setattr(core, "send_message", landing(notice="check it"))
    result = mailbox.send(ctx, who, ids[0], "hello")
    assert (result["status"], result["detail"]) == ("delivered", "check it")
    monkeypatch.setattr(core, "send_message", pasted(lambda *_: None, "check it"))
    monkeypatch.setattr(mailbox, "LANDING_WAIT", 0.0)
    result = mailbox.send(ctx, who, ids[0], "hello again")
    assert result["status"] == "pending"
    assert "do not resend. check it" in str(result["detail"])


def test_a_send_waits_for_a_transcript_written_a_moment_later(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sent: list[str] = []
    polls: list[float] = []
    monkeypatch.setattr(core, "send_message", pasted(lambda _uuid, text: sent.append(text)))
    monkeypatch.setattr(mailbox, "LANDING_WAIT", 30.0)

    def sleep(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 2:
            land(ctx, ids[0], sent[0])

    monkeypatch.setattr(mailbox.time, "sleep", sleep)
    assert mailbox.send(ctx, _cli_who(), ids[0], "hello")["status"] == "delivered"
    assert len(polls) == 2
    assert len(sent) == 1


def test_an_unreadable_transcript_leaves_a_sent_notice_pending(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    for project in ("one", "two"):  # two transcripts for one conversation: refused as evidence
        path = ctx.paths.projects_dir / project / f"{ids[0]}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    result = mailbox.send(ctx, _cli_who(), ids[0], "hello")
    assert result["status"] == "pending"
    assert "do not resend" in str(result["detail"])


def test_the_supervisor_never_waits_for_a_transcript(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="transcript", pid=None)
    mailbox.send(ctx, _cli_who(), ids[0], "hello", "queue")
    live[0] = replace(live[0], kind="interactive", pid=1, status="idle")
    sent: list[str] = []
    monkeypatch.setattr(core, "send_message", pasted(lambda _uuid, text: sent.append(text)))
    monkeypatch.setattr(mailbox, "LANDING_WAIT", 30.0)
    monkeypatch.setattr(mailbox.time, "sleep", lambda _: pytest.fail("the supervisor waited"))
    mailbox.retry(ctx, time.time())
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "pending"
    land(ctx, ids[0], sent[0])
    mailbox.retry(ctx, time.time())
    assert len(sent) == 1
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == "delivered"


@pytest.mark.parametrize(("landed", "status"), [(True, "delivered"), (False, "failed")])
def test_an_old_message_expires_only_when_it_never_landed(
    ctx, fake_claude, monkeypatch, landed, status
):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    typed = _unconfirmed(monkeypatch)
    mailbox.send(ctx, _cli_who(), ids[0], "hello")
    if landed:
        land(ctx, ids[0], typed[0])
    mailbox.retry(ctx, time.time() + mailbox.EXPIRY_SECONDS + 60)
    assert mailbox._messages(ctx, ids[0])[0]["delivery_status"] == status
    assert len(typed) == 1


def _cli_who() -> identity.Caller:
    return identity.Caller(None, "cli", "env")


def test_a_throttle_write_failure_leaves_no_recoverable_mail(ctx, fake_claude, monkeypatch):
    """The throttle slot is reserved before the message is durable."""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)

    def fail(*args, **kwargs):
        msg = "disk full"
        raise CcError(msg)

    monkeypatch.setattr(mailbox, "_throttle_write", fail)
    with pytest.raises(CcError, match="disk full"):
        mailbox.send(ctx, _cli_who(), ids[0], "hello")
    assert mailbox.read_messages(ctx, ids[0]) == []


def test_a_crash_after_the_message_write_cannot_escape_the_throttle(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)

    class Crash(BaseException):
        pass

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(mailbox, "_write", crash)
        with pytest.raises(Crash):
            mailbox.send(ctx, _cli_who(), ids[0], "hello")
    # The reservation survived the crash, so the identical send is a duplicate, not a free pass.
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, _cli_who(), ids[0], "hello")


def test_a_failed_message_write_gives_the_throttle_slot_back(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    original = mailbox._write
    calls = []

    def fail_message(ctx_, uuid, record_, **kwargs):
        if record_.get("kind") == "message" and not calls:
            calls.append(1)
            msg = "cannot write crew mailbox"
            raise CcError(msg)
        original(ctx_, uuid, record_, **kwargs)

    monkeypatch.setattr(mailbox, "_write", fail_message)
    with pytest.raises(CcError, match="cannot write"):
        mailbox.send(ctx, _cli_who(), ids[0], "hello")
    assert mailbox.send(ctx, _cli_who(), ids[0], "hello")["status"] in ("delivered", "pending")


def _write_chunks(monkeypatch: pytest.MonkeyPatch, *, fail_after: int | None) -> None:
    real = os.write
    state = {"calls": 0}

    def short(fd, data):
        state["calls"] += 1
        if fail_after is not None and state["calls"] > fail_after:
            msg = "no space left on device"
            raise OSError(28, msg)
        return real(fd, bytes(data)[:7])

    monkeypatch.setattr(os, "write", short)


def test_a_short_throttle_write_is_completed(ctx, monkeypatch):
    rows: list[dict[str, object]] = [
        {"id": str(n), "at": mailbox._now(), "to": "x", "body": "y" * 40} for n in range(3)
    ]
    _write_chunks(monkeypatch, fail_after=None)
    mailbox._throttle_write(ctx, "cli", rows)
    monkeypatch.undo()
    assert [r["id"] for r in mailbox._throttle_recent(ctx, "cli")] == ["0", "1", "2"]


def test_a_failed_throttle_write_keeps_the_previous_file(ctx, monkeypatch):
    first: list[dict[str, object]] = [
        {"id": "keep", "at": mailbox._now(), "to": "x", "body": "kept"}
    ]
    mailbox._throttle_write(ctx, "cli", first)
    path = mailbox._throttle_path(ctx, "cli")
    before = path.read_bytes()
    bigger: list[dict[str, object]] = [
        {"id": str(n), "at": mailbox._now(), "to": "x", "body": "z" * 40} for n in range(5)
    ]
    _write_chunks(monkeypatch, fail_after=2)
    with pytest.raises(CcError, match="cannot write send throttle"):
        mailbox._throttle_write(ctx, "cli", bigger)
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_an_audit_failure_after_the_message_is_appended_keeps_the_reservation(
    ctx, fake_claude, monkeypatch
):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)

    def fail(*args, **kwargs):
        msg = "audit unavailable"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(mailbox, "_audit", fail)
        with pytest.raises(CcError):
            mailbox.send(ctx, _cli_who(), ids[0], "hello")
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, _cli_who(), ids[0], "hello")


def test_a_released_reservation_does_not_count_toward_the_rate_limit(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    ctx = replace(
        ctx,
        config=replace(ctx.config, crew=config.parse_config("[crew]\nmax_sends_per_minute=1").crew),
    )
    original = mailbox._write
    calls = []

    def fail_once(ctx_, uuid, record_, **kwargs):
        if record_.get("kind") == "message" and not calls:
            calls.append(1)
            msg = "cannot write crew mailbox"
            raise CcError(msg)
        original(ctx_, uuid, record_, **kwargs)

    monkeypatch.setattr(mailbox, "_write", fail_once)
    with pytest.raises(CcError, match="cannot write"):
        mailbox.send(ctx, _cli_who(), ids[0], "first")
    assert mailbox.send(ctx, _cli_who(), ids[0], "second")["status"] in ("delivered", "pending")


def test_a_failed_refusal_status_keeps_the_reservation(ctx, fake_claude, monkeypatch):
    _, ids, _ = _stopped_child(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    original = mailbox._write

    def fail_refusal(ctx_, uuid, record_, **kwargs):
        if record_.get("reason") == mailbox.REASON_RECIPIENT_STOPPED:
            msg = "cannot write crew mailbox"
            raise CcError(msg)
        original(ctx_, uuid, record_, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(mailbox, "_write", fail_refusal)
        mailbox.send(ctx, who, ids[2], "hello")
    with pytest.raises(CcError, match="duplicate"):
        mailbox.send(ctx, who, ids[2], "hello")


def test_a_mismatch_is_audited_for_every_tool_and_a_failed_audit_refuses_the_call(
    ctx, fake_claude, monkeypatch
):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive", status="idle", pid=os.getppid())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ids[2])  # the environment names another session
    monkeypatch.setattr(core.Context, "load", lambda *args, **kwargs: ctx)
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    found = identity.caller()  # no context, as the MCP guard calls it
    assert found.uuid == ids[0]
    assert b"identity-mismatch" in audit.read_bytes()
    original = identity.append_audit_locked

    def refuse(ctx, event):
        msg = "audit unavailable"
        raise CcError(msg)

    monkeypatch.setattr(identity, "append_audit_locked", refuse)
    assert "audit unavailable" in refused("crew_inbox")  # the call is refused, as it was
    monkeypatch.setattr(identity, "append_audit_locked", original)
