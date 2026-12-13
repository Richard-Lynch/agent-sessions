"""Escalations survive ticks and track the waiting lifecycle."""

import json
import time
from dataclasses import replace

import pytest
from inline_snapshot import snapshot
from typer.testing import CliRunner

from agent_sessions import cli, core, mcp_server, picker, sessions, supervise
from agent_sessions.claude import view
from agent_sessions.crew import escalation, identity, mailbox
from tests.conftest import FakeClaude, fixture_json
from tests.test_crew import record
from tests.test_crew_mailbox import setup_mail
from tests.test_view import rendered


def test_visible_permission_and_question_content() -> None:
    rows, _ = rendered("real_permission")
    request = escalation._request(tuple(rows), view.PERMISSION)
    assert "Create file" in request
    assert "hello.txt" in request
    assert "Do you want to create" in request
    assert "1." in request
    question = ("", "Which option?", "", "\u276f 1. First", "  2. Second", "Esc to cancel")
    assert escalation._request(question, view.UNRECOGNISED) == "\n".join(question[1:])
    assert (
        len(escalation._request(("Do you want to " + "é" * 1000,), view.PERMISSION).encode())
        <= 1024
    )


def test_list_and_picker_show_pending_request(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    monkeypatch.setattr(
        escalation, "pending", lambda *_: [{"session": ids[0], "request": "Approve this?"}]
    )
    listing = core.list_sessions(ctx, every_age=True)
    row = next(row for row in listing.rows if row.session.session_id == ids[0])
    assert row.escalation == "Approve this?"
    assert row.session.state.value + "*" in core.format_plain(listing)
    assert "request: Approve this?" in picker.card(row)


def test_escalation_lifecycle(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[2] = replace(live[2], kind="interactive", status="idle")
    live[1] = replace(live[1], kind="interactive", status="waiting")
    request = ["Do you want to run this?", "1. Yes", "2. No"]
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core, "peek", lambda *args, **kwargs: core.Peek(live[1], tuple(request), "", parsed)
    )
    now = time.time()
    escalation.tick(ctx, live, now, {})
    escalation.tick(ctx, live, now + 1, {})
    assert len(escalation.pending(ctx)) == 1
    messages = mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]
    assert isinstance(messages, list)
    assert str(messages[0]["body"]).replace(ids[1], "<uuid>").replace(
        live[1].name, "<name>"
    ) == snapshot(
        "[approval needed] <name> asks: Do you want to run this? — attach with: ccs attach <uuid>"
    )
    long_notice: dict[str, object] = {
        "id": "12345678-rest",
        "from": "cc",
        "from_name": "cc",
        "body": f"[approval needed] node1 asks: {'x' * 1024} — attach with: ccs attach node1",
    }
    assert mailbox._notice(long_notice).endswith(" — attach with: ccs attach node1")
    request[0] = "Do you want to write this?"
    escalation.tick(ctx, live, now + 2, {})
    assert len(escalation.pending(ctx)) == 2
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    result = CliRunner().invoke(cli.app, ["crew", "pending", "--json"])
    assert result.exit_code == 0
    assert "Do you want to write this?" in result.stdout
    result = CliRunner().invoke(cli.app, ["crew", "pending"])
    assert result.exit_code == 0
    assert f"ccs attach {ids[1]}" in result.stdout
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller(ids[0], "session", "env"))
    assert len(mcp_server.crew_pending()) == 2
    live[1] = replace(live[1], status="idle")
    escalation.tick(ctx, live, now + 3, {})
    assert not escalation.pending(ctx)
    assert all(item["status"] == "resolved" for item in escalation._latest(escalation._read(ctx)))
    live[1] = replace(live[1], status="waiting")
    escalation.tick(ctx, live, now + 4, {})
    escalation.tick(ctx, live, now + 86405, {})
    assert escalation._latest(escalation._read(ctx))[-1]["status"] == "expired"


def test_root_has_no_mail(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(None), name="node1"))
    live[2] = replace(live[2], kind="interactive", status="idle")
    live[1] = replace(live[1], kind="interactive", status="waiting")
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core,
        "peek",
        lambda *args, **kwargs: core.Peek(live[1], ("Do you want to continue?",), "", parsed),
    )
    escalation.tick(ctx, live, time.time(), {})
    assert escalation.pending(ctx)[0]["parent"] is None
    assert not mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]


def test_notice_recovers_after_mailbox_write_failure(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="waiting")
    live[2] = replace(live[2], kind="interactive", status="idle")
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core,
        "peek",
        lambda *args, **kwargs: core.Peek(live[1], ("Do you want to continue?",), "", parsed),
    )
    queue = mailbox.queue_system_message

    def fail(*args: object) -> None:
        msg = "mailbox unavailable"
        raise core.CcError(msg)

    monkeypatch.setattr(mailbox, "queue_system_message", fail)
    now = time.time()
    with pytest.raises(core.CcError):
        escalation.tick(ctx, live, now, {})
    monkeypatch.setattr(mailbox, "queue_system_message", queue)
    escalation.tick(ctx, live, now + 1, {})
    escalation.tick(ctx, live, now + 2, {})
    messages = mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]
    assert isinstance(messages, list)
    assert len(messages) == 1
    assert messages[0]["delivery_status"] == "pending"


@pytest.mark.parametrize("missing", ["parent", "resolved_at", "request", "empty"])
def test_invalid_schema_refused(ctx: core.Context, missing: str) -> None:
    item: dict[str, object] = {
        "id": "a",
        "at": "2026-01-01T00:00:00+00:00",
        "session": "s",
        "name": "n",
        "parent": None,
        "request": "question",
        "attach_cmd": "ccs attach s",
        "status": "open",
        "resolved_at": None,
    }
    if missing == "empty":
        item["request"] = ""
    else:
        del item[missing]
    path = ctx.paths.state_dir / "crew" / "escalations.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(item) + "\n")
    with pytest.raises(core.SourceUnreadableError):
        escalation.tick(ctx, [], time.time(), {})


def test_history_disappearance_and_audit_recovery(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="waiting", name="renamed")
    live[2] = replace(live[2], status="idle")
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core,
        "peek",
        lambda *args, **kwargs: core.Peek(live[1], ("Do you want to continue?",), "", parsed),
    )
    append = identity.append_audit_locked

    def fail(*args: object) -> None:
        msg = "audit unavailable"
        raise core.CcError(msg)

    monkeypatch.setattr(identity, "append_audit_locked", fail)
    now = time.time()
    with pytest.raises(core.CcError):
        escalation.tick(ctx, [*live, replace(live[1], pid=None, status="stopped")], now, {})
    monkeypatch.setattr(identity, "append_audit_locked", append)
    escalation.tick(ctx, [*live, replace(live[1], pid=None, status="stopped")], now + 1, {})
    item = escalation.pending(ctx)[0]
    assert item["name"] == "renamed"
    assert item["attach_cmd"] == f"ccs attach {ids[1]}"
    escalation.tick(ctx, [live[0], live[2]], now + 2, {"": "unreadable"})
    assert escalation.pending(ctx)
    escalation.tick(ctx, [live[0], live[2]], now + 3, {})
    assert not escalation.pending(ctx)
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew" / "events.jsonl").read_text().splitlines()
    ]
    assert [e["status"] for e in events if e.get("kind") == "escalation"] == ["open", "resolved"]


def test_supervisor_delivers_and_retries(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[1] = replace(live[1], kind="interactive", status="waiting")
    live[2] = replace(live[2], status="idle")
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core,
        "peek",
        lambda *args, **kwargs: core.Peek(live[1], ("Do you want to continue?",), "", parsed),
    )
    delivered: list[str] = []

    def send(_ctx: core.Context, _uuid: str, request: core.SendRequest) -> None:
        if not delivered:
            delivered.append("busy")
            msg = "busy"
            raise core.CcError(msg)
        delivered.append(request.text)

    monkeypatch.setattr(core, "send_message", send)
    supervisor = supervise.Supervisor(ctx)
    now = time.time()
    supervisor.tick(now)
    messages = mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]
    assert isinstance(messages, list)
    assert messages[0]["delivery_status"] == "pending"
    supervisor.tick(now + 1)
    assert f"ccs attach {ids[1]}" in delivered[-1]
    messages = mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]
    assert isinstance(messages, list)
    assert messages[0]["delivery_status"] == "delivered"


def test_mcp_list_scopes_escalations(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    fake_claude.agents(fixture_json("agents_live.json"))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(None), name="outsider"))
    live[1] = replace(live[1], kind="interactive", status="waiting")
    live[2] = replace(live[2], status="idle")
    parsed = view.View(view.PERMISSION, False, "", False, ())
    monkeypatch.setattr(
        core,
        "peek",
        lambda *args, **kwargs: core.Peek(live[1], ("Do you want to continue?",), "", parsed),
    )
    escalation.tick(ctx, live, time.time(), {})
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *_: identity.Caller(ids[2], "session", "env"))
    assert "Do you want to continue?" not in json.dumps(mcp_server.list_sessions())
    monkeypatch.setattr(identity, "caller", lambda *_: identity.Caller(None, "cli", "env"))
    assert "Do you want to continue?" in json.dumps(mcp_server.list_sessions())
