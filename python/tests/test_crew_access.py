"""Cross-team access must be explicit, narrow and revocable."""

import asyncio
import json
import os
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import time_machine
from typer.testing import CliRunner

from agent_sessions import cli, config, core, sessions
from agent_sessions.config import Account, Accounts
from agent_sessions.crew import access, identity, lineage, mailbox, results
from agent_sessions.errors import CcError
from tests.test_crew import record
from tests.test_crew_mailbox import setup_mail


@pytest.mark.parametrize("end", ["revoked", "expired"])
def test_send_rechecks_after_delivery_lock(ctx, fake_claude, monkeypatch, end):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["send"], "review", 1)["id"])
    access.decide(ctx, key, "grant")
    original = mailbox.keepalive.crew_delivery_lock

    @contextmanager
    def blocked(paths, uuid, **kwargs):
        with original(paths, uuid, **kwargs):
            if end == "revoked":
                access.decide(ctx, key, "revoke")
                yield
            else:
                with time_machine.travel(time.time() + 61):
                    yield

    monkeypatch.setattr(mailbox.keepalive, "crew_delivery_lock", blocked)
    with pytest.raises(CcError, match="lineage"):
        mailbox.send(ctx, who, ids[1], "blocked", "queue")
    assert not any(m["body"] == "blocked" for m in mailbox.read_messages(ctx, ids[1]))


def test_notice_recovers_after_interruption(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    original = mailbox.queue_system_message

    def fail(*args):
        msg = "mailbox unavailable"
        raise CcError(msg)

    monkeypatch.setattr(mailbox, "queue_system_message", fail)
    with pytest.raises(CcError, match="mailbox unavailable"):
        access.request(ctx, who, ids[1], ["send"], "review", 1)
    monkeypatch.setattr(mailbox, "queue_system_message", original)
    access.reconcile_notices(ctx)
    access.reconcile_notices(ctx)
    notices = mailbox.read_messages(ctx, ids[1])
    assert len(notices) == 1
    assert "[access requested]" in str(notices[0]["body"])


@pytest.mark.parametrize(
    ("reason", "expected"), [("review", "duplicate"), ("another", "max_sends")]
)
def test_access_notices_obey_sender_limits(ctx, fake_claude, monkeypatch, reason, expected):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    ctx = replace(
        ctx,
        config=replace(ctx.config, crew=config.parse_config("[crew]\nmax_sends_per_minute=1").crew),
    )
    who = identity.Caller(ids[0], "session", "env")
    access.request(ctx, who, ids[1], ["send"], "review", 1)
    with pytest.raises(CcError, match=expected):
        access.request(ctx, who, ids[1], ["send"], reason, 1)
    assert len(access.listing(ctx)) == 1
    assert len(mailbox.read_messages(ctx, ids[1])) == 1


@pytest.mark.parametrize("kind", ["grant", "revoke"])
def test_missing_access_audit_is_reconciled(ctx, fake_claude, monkeypatch, kind):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["send"], "review", 1)["id"])
    if kind == "revoke":
        access.decide(ctx, key, "grant")
    original = identity.append_audit_locked

    def fail_once(ctx, event):
        if event.get("event") == "access" and event.get("kind") == kind:
            monkeypatch.setattr(identity, "append_audit_locked", original)
            msg = "audit unavailable"
            raise CcError(msg)
        original(ctx, event)

    monkeypatch.setattr(identity, "append_audit_locked", fail_once)
    with pytest.raises(CcError, match="audit unavailable"):
        access.decide(ctx, key, kind)
    assert access.listing(ctx)[0]["status"] == {"grant": "granted", "revoke": "revoked"}[kind]
    access.listing(ctx)
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    mirrors = [json.loads(line) for line in path.read_text().splitlines()]
    assert len([r for r in mirrors if r.get("event") == "access" and r.get("kind") == kind]) == 1


def test_access_write_failure_does_not_create_audit_mirror(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["send"], "review", 1)["id"])
    original = access.os.open

    def fail_access(path, flags, *args):
        if str(path).endswith("access.jsonl"):
            raise PermissionError
        return original(path, flags, *args)

    monkeypatch.setattr(access.os, "open", fail_access)
    with pytest.raises(CcError, match="cannot write access log"):
        access.decide(ctx, key, "grant")
    assert access.listing(ctx)[0]["status"] == "requested"
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    assert not any(
        row.get("event") == "access" and row.get("kind") == "grant"
        for row in (json.loads(line) for line in path.read_text().splitlines())
    )


def test_access_failures_are_audited(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    with pytest.raises(CcError):
        access.request(ctx, who, ids[0], ["send"], "review", 1)
    with pytest.raises(CcError):
        access.decide(ctx, "missing", "grant")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    failures = [json.loads(line) for line in path.read_text().splitlines()]
    failures = [row for row in failures if row.get("event") == "access-failure"]
    assert [(r["action"], r["actor"], r["target"]) for r in failures] == [
        ("request", ids[0], ids[0]),
        ("grant", "cli", "missing"),
    ]
    assert all(row["reason"] for row in failures)


def test_identity_listing_failure_never_uses_environment(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ids[0])

    def fail(*args, **kwargs):
        msg = "account listing unavailable"
        raise OSError(msg)

    monkeypatch.setattr(core, "read_sessions", fail)
    with pytest.raises(CcError, match="cannot establish caller identity"):
        identity.caller(ctx)


def test_failed_owner_identity_is_audited(ctx, fake_claude, monkeypatch):
    setup_mail(ctx, fake_claude, monkeypatch)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)

    def fail(*args):
        msg = "cannot establish caller identity"
        raise CcError(msg)

    monkeypatch.setattr(identity, "caller", fail)
    result = CliRunner().invoke(cli.app, ["crew", "access", "grant", "missing"])
    assert result.exit_code != 0
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    event = json.loads(path.read_text().splitlines()[-1])
    assert (event["action"], event["actor"], event["target"]) == ("grant", "unknown", "missing")
    assert "cannot establish caller identity" in event["reason"]


def test_access_storage_modes_and_unreadable(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    access.request(ctx, who, ids[1], ["send"], "review", 1)
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    original = type(path).read_bytes

    def unreadable(self):
        if self == path:
            raise PermissionError
        return original(self)

    monkeypatch.setattr(type(path), "read_bytes", unreadable)
    with pytest.raises(CcError, match="unreadable"):
        access.allowed(ctx, sessions.read(ctx.paths), who, ids[1], "send")


def test_access_writes_hold_events_lock(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    original_lock = access.keepalive.crew_events_lock
    original_append = access._append
    held = [False]

    @contextmanager
    def observed_lock(paths):
        with original_lock(paths):
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

    def checked_append(ctx, row):
        assert held[0]
        original_append(ctx, row)

    monkeypatch.setattr(access.keepalive, "crew_events_lock", observed_lock)
    monkeypatch.setattr(access, "_append", checked_append)
    key = str(access.request(ctx, who, ids[1], ["send"], "review", 1)["id"])
    access.decide(ctx, key, "grant")


@pytest.mark.parametrize("scope", ["send", "wait", "replies", "events"])
def test_each_scope_is_isolated(ctx, fake_claude, monkeypatch, scope):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(ids[1]), name="member"))
    live[2] = replace(live[2], kind="interactive", status="idle")
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], [scope], "review", 5)["id"])
    access.decide(ctx, key, "grant")
    path = ctx.paths.projects_dir / "project" / f"{ids[2]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "member reply"}]},
            }
        )
        + "\n"
    )
    identity.write_audit(ctx, {"event": "member-marker", "session": ids[2]})

    async def progress(current, total):
        pass

    operations = {
        "send": lambda: mailbox.send(ctx, who, ids[2], "hello", "queue"),
        "wait": lambda: asyncio.run(
            results.wait(ctx, who, results.WaitRequest("team", ids[1], "idle", "all", 1), progress)
        ),
        "replies": lambda: results.replies(ctx, who, ids[2]),
        "events": lambda: results.events(ctx, who),
    }

    for name in ("send", "wait", "replies", "events"):
        if name == "events":
            visible = any(
                row.get("event") == "member-marker" for row in operations[name]()["events"]
            )
            assert visible == (scope == name)
        elif name != scope:
            with pytest.raises(CcError, match="lineage"):
                operations[name]()
        else:
            operations[name]()
    if scope == "replies":
        assert results.replies(ctx, who, ids[2])["replies"][0]["text"] == "member reply"
    if scope == "wait":
        request = results.WaitRequest("team", ids[1], "idle", "all", 1)
        assert asyncio.run(results.wait(ctx, who, request, progress))["outcome"] == "satisfied"


@pytest.mark.parametrize("end", ["expired", "revoked"])
def test_wait_rechecks_while_active(ctx, fake_claude, monkeypatch, end):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["wait"], "review", 1)["id"])
    access.decide(ctx, key, "grant")

    async def sleep(_seconds):
        if end == "revoked":
            access.decide(ctx, key, "revoke")
        else:
            traveller.shift(61)

    async def progress(current, total):
        pass

    monkeypatch.setattr(results.asyncio, "sleep", sleep)
    with (
        time_machine.travel(time.time(), tick=True) as traveller,
        pytest.raises(CcError, match="lineage"),
    ):
        asyncio.run(
            results.wait(
                ctx, who, results.WaitRequest("session", ids[1], "reply", "any", 5), progress
            )
        )


def test_events_reconcile_and_parse_access_once(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="other", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["events"], "review", 5)["id"])
    access.decide(ctx, key, "grant")
    for target in (ids[1], ids[2]) * 5:
        identity.write_audit(ctx, {"event": "marker", "session": target})

    counts = {"parse": 0, "reconcile": 0}
    original_parse = access._parse
    original_reconcile = access._reconcile_audit

    def parse(data):
        counts["parse"] += 1
        return original_parse(data)

    def reconcile(ctx, rows):
        counts["reconcile"] += 1
        return original_reconcile(ctx, rows)

    monkeypatch.setattr(access, "_parse", parse)
    monkeypatch.setattr(access, "_reconcile_audit", reconcile)
    visible = results.events(ctx, who)["events"]
    markers = [row for row in visible if row.get("event") == "marker"]
    assert len(markers) == 5
    assert all(row["session"] == ids[1] for row in markers)
    assert counts == {"parse": 1, "reconcile": 1}


@pytest.mark.parametrize("end", ["revoked", "expired"])
def test_events_recheck_access_and_bound_page(ctx, fake_claude, monkeypatch, end):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["events"], "review", 1)["id"])
    access.decide(ctx, key, "grant")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    start = path.stat().st_size
    identity.write_audit(ctx, {"event": "first", "session": ids[1]})
    identity.write_audit(ctx, {"event": "second", "session": ids[1]})
    boundary = path.stat().st_size
    original = access.event_checker

    def checker(ctx, records, caller):
        permitted = original(ctx, records, caller)
        calls = 0

        def check(target):
            nonlocal calls
            result = permitted(target)
            calls += 1
            if calls == 1:
                if end == "revoked":
                    access.decide(ctx, key, "revoke")
                else:
                    traveller.shift(61)
                identity.write_audit(ctx, {"event": "appended", "session": ids[1]})
            return result

        return check

    monkeypatch.setattr(access, "event_checker", checker)
    with time_machine.travel(time.time(), tick=True) as traveller:
        page = results.events(ctx, who, str(start))
    assert [row["event"] for row in page["events"]] == ["first"]
    assert page["cursor"] == str(boundary)
    owner = identity.Caller(None, "cli", "env")
    assert any(
        row.get("event") == "appended"
        for row in results.events(ctx, owner, page["cursor"])["events"]
    )


def test_event_checker_reloads_on_mtime_change_and_missing_log(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["events"], "review", 1)["id"])
    access.decide(ctx, key, "grant")
    records = sessions.read(ctx.paths)
    checker = access.event_checker(ctx, records, who)
    assert not checker("missing")
    assert not access.allowed(ctx, records, who, "missing", "events")
    assert not access.allowed_locked(ctx, records, who, "missing", "events")
    assert not access.allowed_from_rows([], records, who, "missing", "events")
    assert checker(ids[1])
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    stat = path.stat()
    data = path.read_bytes()
    path.write_bytes(b"!" + data[1:])
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    with pytest.raises(CcError, match="access log is unreadable"):
        checker(ids[1])
    path.unlink()
    assert not checker(ids[1])


@pytest.mark.parametrize("filename", ["access.jsonl", "events.jsonl"])
def test_event_scan_reports_stat_errors(ctx, fake_claude, monkeypatch, filename):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = identity.Caller(ids[0], "session", "env")
    records = sessions.read(ctx.paths)
    original = Path.stat

    def stat(path, *args, **kwargs):
        if path.name == filename:
            msg = "denied"
            raise PermissionError(msg)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    if filename == "events.jsonl":
        with pytest.raises(CcError, match="cannot read crew event log"):
            results.events(ctx, who)
    else:
        with pytest.raises(CcError, match="access log is unreadable"):
            access.event_checker(ctx, records, who)(ids[1])


def test_event_scan_rejects_bad_records_and_limits(ctx, fake_claude, monkeypatch):
    setup_mail(ctx, fake_claude, monkeypatch)
    owner = identity.Caller(None, "cli", "env")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"[]\n")
    with pytest.raises(CcError, match="event log is unreadable"):
        results.events(ctx, owner)
    with pytest.raises(CcError, match="limit must be"):
        results.events(ctx, owner, limit=0)


@pytest.mark.parametrize("missing", [True, False])
def test_event_scan_reports_open_errors(ctx, fake_claude, monkeypatch, missing):
    setup_mail(ctx, fake_claude, monkeypatch)
    owner = identity.Caller(None, "cli", "env")
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{}\n")
    original = Path.open

    def open_file(candidate, *args, **kwargs):
        if candidate == path:
            if missing:
                raise FileNotFoundError
            raise PermissionError
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    with pytest.raises(CcError, match=r"event log is missing|cannot read crew event log"):
        results.events(ctx, owner, since="3")


def test_access_reconcile_handles_missing_and_unreadable_audit(ctx, monkeypatch):
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    access._reconcile_audit(ctx, [])
    original = os.open

    def opening(candidate, *args, **kwargs):
        if Path(candidate) == path:
            raise PermissionError
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    with pytest.raises(CcError, match="cannot read crew audit"):
        access._reconcile_audit(ctx, [])


def test_request_grant_and_revoke(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(ids[1]), name="member"))
    who = identity.Caller(ids[0], "session", "env")
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    with pytest.raises(CcError, match="lineage"):
        access.request(ctx, who, ids[0], ["send"], "reason", 1)
    for ttl in (0, 1441):
        with pytest.raises(CcError, match="TTL"):
            access.request(ctx, who, ids[1], ["send"], "reason", ttl)
    for owner in (identity.Caller(None, "cli", "env"), identity.Caller(None, "unknown", "env")):
        with pytest.raises(CcError):
            access.request(ctx, owner, ids[1], ["send"], "reason", 1)

    request = access.request(ctx, who, ids[1], ["send", "replies", "wait", "events"], "review", 5)
    key = str(request["id"])
    assert request["status"] == "requested"
    assert "[access requested]" in str(mailbox.read_messages(ctx, ids[1])[0]["body"])
    assert access.listing(ctx, who)[0]["status"] == "requested"
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(None, "unknown", "env"))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["crew", "access", "grant", key]).exit_code == 0
    records = sessions.read(ctx.paths)
    for scope in ("send", "replies", "wait", "events"):
        assert access.allowed(ctx, records, who, ids[2], scope)
        assert not access.allowed(ctx, records, who, ids[0], scope)
    with time_machine.travel(time.time() + 301):
        assert all(
            not access.allowed(ctx, records, who, ids[2], scope)
            for scope in ("send", "replies", "wait", "events")
        )
    for action in (core.crew_stop, core.crew_resume, core.crew_detach):
        with pytest.raises(CcError):
            action(ctx, who, ids[2])
    identity.write_audit(ctx, {"event": "team-test", "session": ids[2]})
    assert any(event.get("event") == "team-test" for event in results.events(ctx, who)["events"])
    assert mailbox.send(ctx, who, ids[2], "hello", "queue")["status"] in ("pending", "delivered")
    assert results.replies(ctx, who, ids[2])["replies"] == []

    async def progress(current, total):
        pass

    request_wait = results.WaitRequest("session", ids[2], "idle", "any", 1)
    asyncio.run(results.wait(ctx, who, request_wait, progress))
    assert runner.invoke(cli.app, ["crew", "access", "revoke", key]).exit_code == 0
    with pytest.raises(CcError, match="lineage"):
        mailbox.send(ctx, who, ids[2], "again", "queue")
    with pytest.raises(CcError, match="lineage"):
        results.replies(ctx, who, ids[2])
    assert not any(
        event.get("event") == "team-test" for event in results.events(ctx, who)["events"]
    )
    assert all(
        not access.allowed(ctx, records, who, ids[2], scope)
        for scope in ("send", "replies", "wait", "events")
    )
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [event["kind"] for event in events if event.get("event") == "access"] == [
        "request",
        "grant",
        "revoke",
    ]


def test_corrupt_log_refuses_grants(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    request = access.request(ctx, who, ids[1], ["send"], "review", 5)
    access.decide(ctx, str(request["id"]), "grant")
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    with path.open("a") as stream:
        stream.write("broken\n")
    with pytest.raises(CcError, match="unreadable"):
        access.allowed(ctx, sessions.read(ctx.paths), who, ids[1], "send")


def test_owner_denies_and_session_cannot_grant(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    request = access.request(ctx, who, ids[1], ["send"], "review", 5)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: who)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["crew", "access", "grant", str(request["id"])]).exit_code != 0
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(None, "unknown", "env"))
    assert runner.invoke(cli.app, ["crew", "access", "deny", str(request["id"])]).exit_code == 0
    assert access.listing(ctx, who)[0]["status"] == "denied"


def test_copied_caller_cannot_request(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    home, other = Account("home", ""), Account("other", "/other")
    ctx = replace(ctx, config=replace(ctx.config, accounts=Accounts((home, other), "home")))
    live[0] = replace(live[0], account="other")
    who = identity.Caller(ids[0], "session", "env")
    with pytest.raises(CcError, match="copied by hand"):
        access.request(ctx, who, ids[1], ["send"], "review", 5)


@pytest.mark.parametrize(
    "damage",
    [
        "partial",
        "not-object",
        "fields",
        "empty-scopes",
        "bad-scope",
        "duplicate",
        "transition",
        "changed",
    ],
)
def test_corrupt_records_fail_closed(ctx, fake_claude, monkeypatch, damage):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    access.request(ctx, who, ids[1], ["send"], "review", 5)
    path = ctx.paths.state_dir / "crew" / "access.jsonl"
    original = json.loads(path.read_text())
    row = dict(original)
    if damage == "partial":
        path.write_text('{"id":')
    elif damage == "not-object":
        path.write_text("[]\n")
    elif damage == "fields":
        del row["caller"]
    elif damage == "empty-scopes":
        row["scopes"] = []
    elif damage == "bad-scope":
        row["scopes"] = ["stop"]
    elif damage == "transition":
        row["kind"] = "revoke"
    elif damage == "changed":
        row.update(kind="grant", caller="someone-else")
    if damage not in ("partial", "not-object"):
        prefix = json.dumps(original) + "\n" if damage in ("duplicate", "changed") else ""
        path.write_text(prefix + json.dumps(row) + "\n")
    with pytest.raises(CcError, match="unreadable"):
        access.listing(ctx)


def test_cli_access_validation(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], ["send"], "review", 5)["id"])
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda *args: identity.Caller(None, "unknown", "env"))
    runner = CliRunner()
    assert key in runner.invoke(cli.app, ["crew", "access", "--json"]).output
    assert key in runner.invoke(cli.app, ["crew", "access"]).output
    assert runner.invoke(cli.app, ["crew", "access", "grant", key, "--ttl", "0"]).exit_code != 0
    assert runner.invoke(cli.app, ["crew", "access", "grant", "missing"]).exit_code != 0
    assert runner.invoke(cli.app, ["crew", "access", "grant", key, "--ttl", "1"]).exit_code == 0
    assert runner.invoke(cli.app, ["crew", "access", "deny", key]).exit_code != 0


@pytest.mark.parametrize("end", ["expired", "revoked"])
def test_scope_enforcement_at_operations(ctx, fake_claude, monkeypatch, end):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="other", crew=None))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(
        access.request(ctx, who, ids[2], ["send", "wait", "replies", "events"], "review", 1)["id"]
    )
    access.decide(ctx, key, "grant")
    identity.write_audit(ctx, {"event": "member-marker", "session": ids[2]})
    identity.write_audit(ctx, {"event": "outsider-marker", "session": ids[1]})

    async def progress(current, total):
        pass

    def wait_for(target):
        request = results.WaitRequest("session", target, "idle", "any", 1)
        return asyncio.run(results.wait(ctx, who, request, progress))

    def check_refused(target):
        with pytest.raises(CcError, match="lineage"):
            mailbox.send(ctx, who, target, "hello", "queue")
        with pytest.raises(CcError, match="lineage"):
            results.replies(ctx, who, target)
        with pytest.raises(CcError, match="lineage"):
            wait_for(target)

    check_refused(ids[1])
    visible = results.events(ctx, who)["events"]
    assert any(row.get("event") == "member-marker" for row in visible)
    assert not any(row.get("event") == "outsider-marker" for row in visible)
    assert mailbox.send(ctx, who, ids[2], "hello", "queue")["status"] in ("pending", "delivered")
    assert results.replies(ctx, who, ids[2])["replies"] == []
    wait_for(ids[2])
    if end == "revoked":
        access.decide(ctx, key, "revoke")
    with time_machine.travel(time.time() + (61 if end == "expired" else 0)):
        check_refused(ids[2])
        assert not any(
            row.get("event") == "member-marker" for row in results.events(ctx, who)["events"]
        )


def test_team_wait_checks_all_targets_before_reading_transcripts(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[0], lambda _: replace(record(ids[1]), name="caller"))
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="parent"))
    sessions.update(ctx.paths, ids[2], lambda _: replace(record(ids[1]), name="sibling"))
    sessions.update(ctx.paths, "outside", lambda _: replace(record(ids[2]), name="outside"))
    who = identity.Caller(ids[0], "session", "env")

    def unexpected_read(*args):
        pytest.fail("read an unauthorized transcript")

    async def progress(current, total):
        pass

    monkeypatch.setattr(results, "_read_reply", unexpected_read)
    request = results.WaitRequest("team", ids[2], "reply", "all", 1)
    with pytest.raises(CcError, match="lineage"):
        asyncio.run(results.wait(ctx, who, request, progress))


def test_access_request_reserves_its_throttle_slot_before_it_is_durable(
    ctx, fake_claude, monkeypatch
):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")

    def fail(*args, **kwargs):
        msg = "disk full"
        raise CcError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(mailbox, "_throttle_write", fail)
        with pytest.raises(CcError, match="disk full"):
            access.request(ctx, who, ids[1], ["send"], "review", 1)
    assert access.listing(ctx) == []

    class Crash(BaseException):
        pass

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(access, "_append", crash)
        with pytest.raises(Crash):
            access.request(ctx, who, ids[1], ["send"], "review", 1)
    with pytest.raises(CcError, match="duplicate"):
        access.request(ctx, who, ids[1], ["send"], "review", 1)


def test_request_naming_a_member_resolves_to_the_team_root(ctx, fake_claude, monkeypatch):
    """https://github.com/code-is-magic/agent-sessions/issues/141"""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    root, child, outsider = ids
    sessions.update(ctx.paths, outsider, lambda _: replace(record(), name="outsider", crew=None))
    sessions.update(ctx.paths, root, lambda _: replace(record(), name="lead", crew=None))
    sessions.update(ctx.paths, child, lambda _: replace(record(root), name="worker"))
    who = identity.Caller(outsider, "session", "env")
    key = str(access.request(ctx, who, "worker", ["send"], "review", 30)["id"])
    row = next(r for r in access.listing(ctx) if r["id"] == key)
    assert row["team_root"] == root
    assert str(mailbox.read_messages(ctx, root)[0]["body"]).startswith("[access requested]")
    assert mailbox.read_messages(ctx, child) == []
    # A grant now covers the whole team, not only the named member's subtree.
    access.decide(ctx, key, "grant")
    records = sessions.read(ctx.paths)
    assert access.allowed(ctx, records, who, root, "send")
    assert access.allowed(ctx, records, who, child, "send")


def test_cousin_can_request_access(ctx, fake_claude, monkeypatch):
    """R -> A -> caller and R -> B -> target: the target is outside the caller's lineage."""
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    caller, target = ids[0], ids[1]
    r, a, b = (str(uuid4()) for _ in range(3))
    for key, name, parent in (
        (r, "root", None),
        (a, "a", r),
        (b, "b", r),
        (caller, "caller", a),
        (target, "target", b),
    ):
        sessions.update(ctx.paths, key, lambda _, n=name, p=parent: replace(record(p), name=n))
    who = identity.Caller(caller, "session", "env")
    key = str(access.request(ctx, who, "target", ["send"], "review", 30)["id"])
    assert next(row for row in access.listing(ctx) if row["id"] == key)["team_root"] == r
    with pytest.raises(CcError, match="unnecessary"):
        access.request(ctx, who, "a", ["send"], "review", 30)


def test_team_root_stops_at_an_independent_member():
    def member(parent, *, independent=False):
        crew = sessions.Crew(parent, "session", 1, independent, "2026-01-01", "work")
        return replace(record(), crew=crew)

    records = {
        "a": replace(record(), crew=None),
        "b": member("a"),
        "c": member("b", independent=True),
        "d": member("c"),
        "x": member("y"),
        "y": member("x"),
    }
    assert [lineage.team_root_of(records, k) for k in "abcd"] == ["a", "a", "c", "c"]
    assert lineage.team_root_of(records, "x") in {"x", "y"}
    assert lineage.team_root_of(records, "missing") == "missing"


def _granted_with_missing_mirror(ctx, ids, scopes, monkeypatch):
    """A grant on the first session's team whose audit mirror was never written."""
    sessions.update(ctx.paths, ids[1], lambda _: replace(record(), name="team", crew=None))
    who = identity.Caller(ids[0], "session", "env")
    key = str(access.request(ctx, who, ids[1], scopes, "review", 5)["id"])
    original = identity.append_audit_locked

    def fail_once(ctx, event):
        if event.get("event") == "access" and event.get("kind") == "grant":
            monkeypatch.setattr(identity, "append_audit_locked", original)
            msg = "audit unavailable"
            raise CcError(msg)
        original(ctx, event)

    monkeypatch.setattr(identity, "append_audit_locked", fail_once)
    with pytest.raises(CcError, match="audit unavailable"):
        access.decide(ctx, key, "grant")
    return who


def _mirrors(ctx, kind):
    path = ctx.paths.state_dir / "crew" / "events.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [r for r in rows if r.get("event") == "access" and r.get("kind") == kind]


def test_a_read_that_can_be_abandoned_never_writes_the_audit_log(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _granted_with_missing_mirror(ctx, ids, ["wait"], monkeypatch)
    assert not _mirrors(ctx, "grant")
    audit = ctx.paths.state_dir / "crew" / "events.jsonl"
    before = audit.read_bytes()
    poller = results._Poller(ctx, who, results.WaitRequest("session", ids[1], "idle", "any", 1))
    poller.validate()  # what a worker the wait may abandon runs: the grant is honoured ...
    poller.setup()
    poller.poll()
    assert audit.read_bytes() == before  # ... and nothing is written
    assert [row["kind"] for row in poller.audit_gaps] == ["grant"] * len(poller.audit_gaps)
    assert poller.audit_gaps  # the mirror it found missing is handed back instead


@pytest.mark.parametrize("scope", ["wait", "send"])
def test_the_wait_still_completes_the_audit_it_read_and_keeps_its_checks(
    ctx, fake_claude, monkeypatch, scope
):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _granted_with_missing_mirror(ctx, ids, [scope], monkeypatch)

    async def progress(current, total):
        pass

    request = results.WaitRequest("session", ids[1], "idle", "any", 1)
    if scope == "wait":
        assert asyncio.run(results.wait(ctx, who, request, progress))["outcome"] in (
            "satisfied",
            "timeout",
        )
    else:  # a grant for another scope is still refused, and the record it read is still mirrored
        with pytest.raises(CcError, match="lineage"):
            asyncio.run(results.wait(ctx, who, request, progress))
    assert len(_mirrors(ctx, "grant")) == 1  # written once, by the wait, outside the read
    if scope == "wait":
        asyncio.run(results.wait(ctx, who, request, progress))
        assert len(_mirrors(ctx, "grant")) == 1  # never twice


def test_a_listing_made_for_an_abandonable_read_does_not_follow(ctx, fake_claude, monkeypatch):
    live, ids = setup_mail(ctx, fake_claude, monkeypatch)
    followed = []
    monkeypatch.setattr(core.follow, "follow", lambda *args: followed.append(args))
    monkeypatch.setattr(
        core, "read_sessions", lambda c, **_: (c.follow(live), live)[1]
    )  # as the real one does
    who = identity.Caller(ids[0], "session", "env")
    poller = results._Poller(ctx, who, results.WaitRequest("session", ids[1], "idle", "any", 1))
    poller.validate()
    poller.setup()
    poller.poll()
    assert followed == []
    core.read_sessions(ctx, include_all=True)  # every other command still does
    assert len(followed) == 1


def test_a_mirror_that_cannot_be_written_refuses_the_wait_as_before(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _granted_with_missing_mirror(ctx, ids, ["wait"], monkeypatch)
    reserve = results._reserve
    asked = []

    def room(key):
        asked.append(key)
        return key != results.WRITES_KEY and reserve(key)  # nothing can be written

    monkeypatch.setattr(results, "_reserve", room)

    async def progress(current, total):
        pass

    request = results.WaitRequest("session", ids[1], "idle", "any", 1)
    with pytest.raises(CcError, match="crew audit could not be written"):
        asyncio.run(results.wait(ctx, who, request, progress))  # no data without the record
    assert asked.count(results.WRITES_KEY) == 1  # the mirror's own write, and no other


def test_a_mirror_whose_write_fails_refuses_the_wait(ctx, fake_claude, monkeypatch):
    _, ids = setup_mail(ctx, fake_claude, monkeypatch)
    who = _granted_with_missing_mirror(ctx, ids, ["wait"], monkeypatch)

    def refuse(ctx, event):
        msg = "audit unavailable"
        raise CcError(msg)

    monkeypatch.setattr(identity, "append_audit_locked", refuse)

    async def progress(current, total):
        pass

    request = results.WaitRequest("session", ids[1], "idle", "any", 1)
    with pytest.raises(CcError, match="audit unavailable"):
        asyncio.run(results.wait(ctx, who, request, progress))
