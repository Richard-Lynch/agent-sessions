"""Permission request decisions remain durable and cannot be overwritten."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client
from typer.testing import CliRunner

from agent_sessions import accounts, cli, core, mcp_server, sessions
from agent_sessions.config import Account, Accounts
from agent_sessions.crew import approvals, identity, mailbox
from agent_sessions.errors import CcError, SourceUnreadableError
from tests.conftest import FakeClaude
from tests.test_crew_mailbox import setup_mail


def test_owner_cli_decisions(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda _ctx: identity.Caller(None, "unknown", "env"))
    first = approvals.create(ctx, "child", "parent", "Bash", {}, "manual")
    second = approvals.create(ctx, "child", "parent", "Edit", {}, "manual")
    runner = CliRunner()
    listed = runner.invoke(cli.app, ["crew", "approvals", "--json"])
    assert listed.exit_code == 0
    assert len(json.loads(listed.stdout)) == 2
    assert runner.invoke(cli.app, ["crew", "approve", str(first["id"])[:8]]).exit_code == 0
    assert (
        runner.invoke(cli.app, ["crew", "deny", str(second["id"])[:8], "--reason", "No"]).exit_code
        == 0
    )
    decided = approvals.list_requests(ctx, 300)
    assert [item["status"] for item in decided] == ["approved", "denied"]
    assert decided[1]["reason"] == "No"
    assert all(item["approver"] == "owner" for item in decided)
    monkeypatch.setattr(identity, "caller", lambda _ctx: identity.Caller("child", "session", "env"))
    assert runner.invoke(cli.app, ["crew", "approve", str(first["id"])]).exit_code != 0


def test_decision_and_audit(ctx: core.Context) -> None:
    request = approvals.create(ctx, "child", "parent", "Bash", {"command": "true"}, "manual")
    decided = approvals.decide(ctx, str(request["id"])[:8], "approved", "owner", 300)
    assert decided["status"] == "approved"
    with pytest.raises(CcError, match="already decided"):
        approvals.decide(ctx, str(request["id"]), "denied", "parent", 300)
    assert approvals.list_requests(ctx, 300) == [decided]
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [event["status"] for event in events] == ["open", "approved"]
    assert events[-1]["approver"] == "owner"
    assert path.stat().st_mode & 0o777 == 0o600


def test_expiry_and_corrupt_history(ctx: core.Context) -> None:
    request = approvals.create(ctx, "child", "parent", "Edit", "\n" * 10000, "manual")
    assert len(json.dumps(request["tool_input"]).encode()) <= 4096
    assert approvals.list_requests(ctx, 0)[0]["status"] == "expired"
    path = ctx.paths.state_dir / "crew" / "approvals.jsonl"
    assert path.stat().st_mode & 0o777 == 0o600
    path.write_text("broken")
    with pytest.raises(CcError, match="unreadable"):
        approvals.list_requests(ctx, 300)


def test_audit_reconciled_and_corruption_refused(ctx: core.Context) -> None:
    request = approvals.create(ctx, "child", "parent", "Bash", {}, "manual")
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    audit.write_text("")
    approvals.list_requests(ctx, 300)
    assert json.loads(audit.read_text())["id"] == request["id"]
    audit.write_text("broken")
    with pytest.raises(CcError, match="unreadable"):
        approvals.decide(ctx, str(request["id"]), "approved", "owner", 300)
    history = ctx.paths.state_dir / "crew" / "approvals.jsonl"
    assert len(history.read_text().splitlines()) == 1


def test_denial_and_unknown_id(ctx: core.Context) -> None:
    request = approvals.create(ctx, "child", "parent", "Edit", {}, "manual")
    with pytest.raises(CcError, match="missing or ambiguous"):
        approvals.decide(ctx, "missing", "approved", "owner", 300)
    with pytest.raises(CcError, match="invalid approval decision"):
        approvals.decide(ctx, "", "approved", "owner", 300)
    decided = approvals.decide(ctx, str(request["id"]), "denied", "parent", 300, "No")
    assert decided["reason"] == "No"
    assert decided["approver"] == "parent"
    assert decided["status"] == "denied"


@pytest.mark.parametrize("change", [{"status": "bad"}, {"parent": 1}, {"at": "2020-01-01"}])
def test_invalid_history_refused(ctx: core.Context, change: dict[str, object]) -> None:
    request = approvals.create(ctx, "child", "parent", "Edit", {}, "manual")
    path = ctx.paths.state_dir / "crew" / "approvals.jsonl"
    path.write_text(json.dumps({**request, **change}) + "\n")
    with pytest.raises(CcError, match="unreadable"):
        approvals.list_requests(ctx, 300)


def test_parent_scope_and_ceiling(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")
    ref = str(request["id"])[:8]
    assert len(approvals.parent_requests(ctx, who)) == 1
    monkeypatch.setattr(core, "crew_ceiling", lambda *_: ("acceptEdits", ""))
    with pytest.raises(CcError, match="ccs crew approve"):
        approvals.parent_decide(ctx, who, ref, "approved")
    with pytest.raises(CcError, match="not your child's"):
        approvals.parent_decide(ctx, identity.Caller(ids[2], "session", "env"), ref, "denied")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    refusals = [event for event in events if event.get("kind") == "approval-refusal"]
    assert [(e["actor"], e["request"], e["decision"]) for e in refusals] == [
        (ids[0], ref, "approved"),
        (ids[2], ref, "denied"),
    ]
    assert all(e["reason"] for e in refusals)
    assert approvals.list_requests(ctx, 300)[0]["status"] == "open"
    assert approvals.parent_decide(ctx, who, ref, "denied", "No")["reason"] == "No"


@pytest.mark.parametrize("status", ["approved", "denied", "expired"])
def test_hook_waits_for_decision(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(identity, "caller", lambda _: identity.Caller(ids[1], "session", "env"))

    def decide_on_sleep(_: float) -> None:
        item = approvals.list_requests(ctx, 300)[0]
        if status == "expired":
            approvals.list_requests(ctx, 0)
        else:
            approvals.decide(ctx, str(item["id"]), status, "owner", 300, "No")

    if status == "expired":
        ctx = replace(
            ctx, config=replace(ctx.config, crew=replace(ctx.config.crew, approval_timeout_s=1))
        )
    else:
        monkeypatch.setattr(approvals.time, "sleep", decide_on_sleep)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    payload = {
        "session_id": ids[1],
        "tool_name": "Bash",
        "tool_input": {},
        "permission_mode": "manual",
    }
    result = CliRunner().invoke(cli.app, ["crew", "_approval-hook"], input=json.dumps(payload))
    assert result.exit_code == 0
    if status == "expired":
        assert result.stdout == ""
    else:
        decision = json.loads(result.stdout)["hookSpecificOutput"]["decision"]
        assert (
            decision
            == {
                "approved": {"behavior": "allow"},
                "denied": {"behavior": "deny", "message": "No"},
            }[status]
        )
    messages = mailbox.inbox(ctx, ids[0], mark_read=False)["messages"]
    assert isinstance(messages, list)
    assert "approval needed" in str(messages[0]["body"])


def test_hook_command_output_and_error(ctx: core.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(approvals, "hook", lambda *_: {"behavior": "allow"})
    runner = CliRunner()
    result = runner.invoke(cli.app, ["crew", "_approval-hook"], input="{}")
    assert json.loads(result.stdout)["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
    result = runner.invoke(cli.app, ["crew", "_approval-hook"], input="invalid")
    assert result.exit_code == 0
    assert result.stdout == ""
    monkeypatch.setattr(approvals, "hook", lambda *_: {"behavior": "deny", "message": "No"})
    result = runner.invoke(cli.app, ["crew", "_approval-hook"], input="{}")
    assert json.loads(result.stdout)["hookSpecificOutput"]["decision"]["message"] == "No"
    monkeypatch.setattr(approvals, "hook", lambda *_: None)
    assert runner.invoke(cli.app, ["crew", "_approval-hook"], input="{}").stdout == ""


@pytest.mark.parametrize(
    ("mode", "tool", "allowed"),
    [
        ("bypassPermissions", "Bash", True),
        ("acceptEdits", "Edit", True),
        ("acceptEdits", "Bash", False),
        ("manual", "Read", False),
        ("auto", "Bash", False),
    ],
)
def test_parent_approval_modes(ctx, fake_claude, monkeypatch, mode, tool, allowed):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    live[0] = replace(live[0], kind="interactive")
    parent_record = sessions.read(ctx.paths)[ids[0]]
    sessions.update(
        ctx.paths,
        ids[0],
        lambda _: replace(parent_record, backend="tmux", argv=("--permission-mode", mode)),
    )
    who = identity.Caller(ids[0], "session", "env")
    request = approvals.create(ctx, ids[1], ids[0], tool, {}, "manual")
    if allowed:
        assert (
            approvals.parent_decide(ctx, who, str(request["id"]), "approved")["status"]
            == "approved"
        )
    else:
        with pytest.raises(CcError, match="ccs crew approve"):
            approvals.parent_decide(ctx, who, str(request["id"]), "approved")


def test_parent_deny_rule_and_unidentified(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")
    monkeypatch.setattr(core, "crew_ceiling", lambda *_: ("danger", ""))
    path = accounts.claude_paths(ctx.config, None, ctx.paths.home).dir / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"deny": ["Bash(*)"]}}))
    with pytest.raises(CcError, match="ccs crew approve"):
        approvals.parent_decide(
            ctx, identity.Caller(ids[0], "session", "env"), str(request["id"]), "approved"
        )
    with pytest.raises(CcError, match="identity"):
        approvals.parent_requests(ctx, identity.Caller(None, "unknown", "env"))


def test_parent_copied_conversation_refused(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    home, other = Account("home", ""), Account("other", "/other")
    ctx = replace(ctx, config=replace(ctx.config, accounts=Accounts((home, other), "home")))
    live[0] = replace(live[0], account="other")
    with pytest.raises(CcError, match="copied by hand"):
        approvals.parent_requests(ctx, identity.Caller(ids[0], "session", "env"))


def test_recognize_only_unchanged_crew_settings(ctx):
    child = "00000000-0000-4000-8000-000000000001"
    path = approvals.settings_file(ctx, child)
    flags = ["--settings", path]
    assert approvals.own_settings(ctx, child, flags)
    assert not approvals.own_settings(ctx, child, [*flags, "--setting-sources", "user"])
    Path(path).write_text('{"permissions": {"allow": ["Bash"]}}')
    assert not approvals.own_settings(ctx, child, flags)


def test_mcp_decision_uses_request_id_argument(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *_: identity.Caller(ids[0], "session", "env"))
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")

    async def run():
        async with Client(mcp_server.server) as client:
            return (
                await client.call_tool(
                    "crew_deny", {"request_id": str(request["id"]), "reason": "No"}
                )
            ).data

    result = asyncio.run(run())
    assert result["status"] == "denied"


def test_hook_refuses_bad_identity_and_payload(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(approvals.time, "sleep", lambda _: None)
    assert approvals.hook(ctx, None) is None
    assert approvals.hook(ctx, {"session_id": ids[1]}) is None
    with pytest.raises(CcError, match="identity"):
        approvals.hook(
            ctx, {"session_id": "unknown", "tool_name": "Read", "permission_mode": "manual"}
        )


def test_hook_copied_child_refused(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    ctx = replace(
        ctx,
        config=replace(
            ctx.config, accounts=Accounts((Account("home", ""), Account("other", "/other")), "home")
        ),
    )
    live[1] = replace(live[1], account="other")
    monkeypatch.setattr(
        identity, "caller", lambda _: identity.Caller(ids[1], "session", "ppid", live[1])
    )
    with pytest.raises(CcError, match="copied by hand"):
        approvals.hook(
            ctx, {"session_id": ids[1], "tool_name": "Bash", "permission_mode": "manual"}
        )
    assert approvals.list_requests(ctx, 300) == []


def test_hook_ambiguous_or_unidentified_refused(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    payload = {"session_id": ids[1], "tool_name": "Bash", "permission_mode": "manual"}
    monkeypatch.setattr(identity, "caller", lambda _: identity.Caller(ids[0], "session", "env"))
    with pytest.raises(CcError, match="identity"):
        approvals.hook(ctx, payload)
    monkeypatch.setattr(
        identity, "caller", lambda _: identity.Caller(ids[1], "session", "ppid", live[1])
    )
    live.append(replace(live[1], pid=999999))
    with pytest.raises(CcError, match="ambiguous"):
        approvals.hook(ctx, payload)
    assert approvals.list_requests(ctx, 300) == []


def test_structured_corruption(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")
    audit = ctx.paths.state_dir / "crew/events.jsonl"
    audit.write_text('{"kind":"approval","id":[],"status":"open"}\n')
    with pytest.raises(SourceUnreadableError):
        approvals.list_requests(ctx, 300)
    audit.write_text("")
    del request["parent"]
    (ctx.paths.state_dir / "crew/approvals.jsonl").write_text(json.dumps(request) + "\n")
    with pytest.raises(SourceUnreadableError):
        approvals.parent_requests(ctx, identity.Caller(ids[0], "session", "env"))


def test_hook_settings_fail_closed(ctx):
    child = "00000000-0000-4000-8000-000000000001"
    path = approvals.settings_file(ctx, child)
    with pytest.raises(CcError, match="cannot write crew hook settings"):
        approvals.settings_file(ctx, child)
    assert not approvals.own_settings(ctx, child, ["--settings", "wrong"])
    Path(path).unlink()
    assert not approvals.own_settings(ctx, child, ["--settings", path])


def test_expired_decision_and_ceiling_error(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")
    with pytest.raises(CcError, match="expired"):
        approvals.decide(ctx, str(request["id"]), "approved", "owner", 0)
    request = approvals.create(ctx, ids[1], ids[0], "Bash", {}, "manual")

    def fail(*_):
        msg = "cannot determine mode"
        raise CcError(msg)

    monkeypatch.setattr(core, "crew_ceiling", fail)
    with pytest.raises(CcError, match="owner can run ccs crew approve"):
        approvals.parent_decide(
            ctx, identity.Caller(ids[0], "session", "env"), str(request["id"]), "approved"
        )


def test_owner_text_listing(ctx, monkeypatch):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *_: identity.Caller(None, "unknown", "env"))
    runner = CliRunner()
    assert "no approval requests" in runner.invoke(cli.app, ["crew", "approvals"]).stdout
    request = approvals.create(ctx, "child", None, "Read", {}, "manual")
    assert str(request["id"])[:8] in runner.invoke(cli.app, ["crew", "approvals"]).stdout
