"""Crew cascade order, independence, failures and audit."""

import fcntl
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, mcp_server, sessions
from agent_sessions.claude.state import Session
from agent_sessions.crew import identity
from agent_sessions.errors import CcError


@pytest.mark.parametrize("operation", ["write", "replace"])
def test_cascade_continues_after_stop_recording_fails(ctx, monkeypatch, operation):
    live = [Session("background", u, u, u, "/", 1, None, None, None) for u in ("root", "child")]
    for uuid, parent in [("root", None), ("child", "root")]:
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "resolve_session", lambda *args: live[0])
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)
    monkeypatch.setattr(
        core,
        "observe",
        lambda ctx, uuid, account: core.Observed(
            uuid, core.Where.BG, live=next(s for s in live if s.session_id == uuid)
        ),
    )
    stopped = []
    monkeypatch.setattr(core, "_stop_job", lambda ctx, account, s, pacing: stopped.append(s.id))
    method = "write_text" if operation == "write" else "replace"
    original = getattr(Path, method)
    failed = False

    def fail_once(path, *args, **kwargs):
        nonlocal failed
        if path == ctx.paths.sessions_file.with_suffix(".tmp") and not failed:
            failed = True
            msg = f"{operation} failed"
            raise OSError(msg)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, fail_once)
    outcome = core.StopResult()
    core.stop_session(ctx, "root", result=outcome)
    assert stopped == ["child", "root"]
    assert outcome.stopped == ["root"]
    assert outcome.failed == [
        {
            "session": "child",
            "reason": f"child stopped but recording the stop failed: {operation} failed",
        }
    ]


def test_cascade_covers_children_still_starting(ctx, monkeypatch):
    """One has no process, one got it since the first read, one is not even listed yet."""
    for uuid, since in (("root", ""), ("new", ""), ("late", ""), ("gone", sessions.now_iso())):
        crew = sessions.Crew(None if uuid == "root" else "root", "session", 1, False, "now", "t")
        record = sessions.Record("bg", "/", uuid, crew=crew, starting_since=since)
        sessions.update(ctx.paths, uuid, lambda _, r=record: r)

    def row(uuid, pid):
        now_ms = int(time.time() * 1000)
        return Session("background", uuid, uuid, uuid, "/", pid, None, "blocked", now_ms)

    root = row("root", 1)
    monkeypatch.setattr(
        core,
        "read_sessions",
        lambda _ctx, *, include_all: (
            [root, row("new", None), row("late", 2)] if include_all else [root]
        ),
    )
    stopped = []
    monkeypatch.setattr(core, "_stop_one", lambda _ctx, s, **_: stopped.append(s.session_id))
    outcome = core.StopResult()
    core.stop_session(ctx, "root", result=outcome)
    assert sorted(stopped) == ["late", "new", "root"]
    assert [item["session"] for item in outcome.failed] == ["gone"]


def test_cascade_and_no_cascade(ctx, monkeypatch):
    parents = {
        "root": None,
        "child": "root",
        "leaf": "child",
        "keep": "child",
        "ind": "root",
        "inside": "ind",
    }
    for uuid, parent in parents.items():
        crew = sessions.Crew(parent, "session", 1, uuid == "ind", "now", "task")
        sessions.update(
            ctx.paths, uuid, lambda _, c=crew, name=uuid: sessions.Record("bg", "/", name, crew=c)
        )
    live = [Session("background", u, u, u, "/", 1, None, None, None) for u in parents]
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "resolve_session", lambda ctx, ref, found: live[0])
    monkeypatch.setattr(
        core,
        "keepalive_entry",
        lambda ctx, s: SimpleNamespace(key="pin") if s.session_id == "keep" else None,
    )
    stopped = []

    def stop(ctx, session, **kwargs):
        stopped.append(session.session_id)
        if session.session_id == "leaf":
            msg = "failed"
            raise CcError(msg)

    monkeypatch.setattr(core, "_stop_one", stop)
    result = core.StopResult()
    core.stop_session(ctx, "root", result=result)
    assert stopped == ["leaf", "child", "root"]
    assert result.failed == [{"session": "leaf", "reason": "failed"}]
    assert result.skipped_independent == ["ind"]
    assert result.skipped == [{"session": "keep", "reason": "keepalive session 'pin'"}]
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [event["kind"] for event in events] == [
        "stop-skipped",
        "stop-skipped",
        "stop-failed",
        "stop",
        "stop",
    ]
    assert all(event["by"] == "cli" and event["cascade_root"] == "root" for event in events)
    stopped.clear()
    core.stop_session(ctx, "root", result=core.StopResult(cascade=False))
    assert stopped == ["root"]


def test_scope_and_detach(ctx, monkeypatch):
    parents = {
        "root": None,
        "child": "root",
        "grandchild": "child",
        "greatgrandchild": "grandchild",
        "sibling": "root",
        "stranger": None,
    }
    for uuid, parent in parents.items():
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    monkeypatch.setattr(core.Context, "read", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core,
        "resolve_resumable",
        lambda ref, reg, only="": Session("background", ref, ref, ref, "/", 1, None, None, None),
    )
    caller = identity.Caller("child", "session", "env")
    assert core.crew_target(ctx, caller, "grandchild") == "grandchild"
    for ref in ("root", "sibling", "stranger", "child"):
        with pytest.raises(CcError, match="descendant"):
            core.crew_target(ctx, caller, ref)
    with pytest.raises(CcError, match="managed"):
        core.crew_target(ctx, caller, "unknown")
    assert core.crew_detach(ctx, caller, "grandchild") == "grandchild"
    detached = sessions.read(ctx.paths)["grandchild"].crew
    assert detached is not None
    assert detached.independent
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["kind"] == "detach"
    assert event["by"] == "child"
    order = core.StopResult()
    assert core._cascade_order(ctx, "child", order) == []
    assert order.skipped_independent == ["grandchild"]
    assert core.crew_target(ctx, identity.Caller(None, "cli", "env"), "root") == "root"


def test_keepalive_and_target_failure(ctx, monkeypatch):
    for uuid, parent in [("root", None), ("child", "root")]:
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    live = [Session("background", u, u, u, "/", 1, None, None, None) for u in ("root", "child")]
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "resolve_session", lambda *args: live[0])
    monkeypatch.setattr(
        core,
        "keepalive_entry",
        lambda ctx, s: SimpleNamespace(key="pin") if s.session_id == "child" else None,
    )

    def fail(*args, **kwargs):
        msg = "target failed"
        raise CcError(msg)

    monkeypatch.setattr(core, "_stop_one", fail)
    result = core.StopResult()
    with pytest.raises(CcError, match="target failed"):
        core.stop_session(ctx, "root", result=result)
    assert result.skipped == [{"session": "child", "reason": "keepalive session 'pin'"}]
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [event["kind"] for event in events] == ["stop-skipped", "stop-failed"]


def test_mcp_lifecycle_tools(ctx, monkeypatch):
    caller = identity.Caller("parent", "session", "env")
    monkeypatch.setattr(identity, "caller", lambda: caller)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "crew_target", lambda ctx, who, ref: ref)
    calls = []

    def start(ctx, ref, options):
        calls.append((ref, options.detach))
        return "started"

    monkeypatch.setattr(core, "_resume_start", start)
    monkeypatch.setattr(core, "_resume_finish", lambda ctx, started, pacing, by: calls.append(by))
    monkeypatch.setattr(mcp_server, "_started", lambda ctx, result: {"outcome": "resumed"})
    assert mcp_server.crew_resume("child") == {"outcome": "resumed"}
    assert calls == [("child", True), "parent"]
    monkeypatch.setattr(core, "crew_detach", lambda ctx, who, ref: ref)
    assert mcp_server.crew_detach("child") == {"session": "child", "independent": True}
    target = Session("background", "child", "child", "child", "/", 1, None, None, None)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [target])
    monkeypatch.setattr(core, "resolve_session", lambda *args: target)
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)

    def stop(ctx, ref, *, force, pacing, outcome):
        assert outcome.by == "parent"
        outcome.stopped.append(ref)

    monkeypatch.setattr(core, "_stop_session_locked", stop)
    assert mcp_server.crew_stop("child")["stopped"] == ["child"]


def test_mcp_lifecycle_scope(ctx, monkeypatch):
    for uuid, parent in [
        ("root", None),
        ("child", "root"),
        ("sibling", "root"),
        ("leaf", "child"),
        ("stranger", None),
    ]:
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("child", "session", "env"))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core.Context, "read", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core,
        "resolve_resumable",
        lambda ref, reg, only="": Session("background", ref, ref, ref, "/", 1, None, None, None),
    )
    for tool in (mcp_server.crew_stop, mcp_server.crew_resume, mcp_server.crew_detach):
        for ref in ("root", "sibling", "stranger", "child"):
            with pytest.raises(ToolError, match="descendant"):
                tool(ref)


def test_cli_reports_child_failure_and_no_cascade(ctx, monkeypatch):
    target = Session("background", "root", "root", "root", "/", 1, None, None, None)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    seen = []

    def stop(ctx, ref, *, force, result):
        seen.append(result.cascade)
        result.stopped.append("root")
        if result.cascade:
            result.failed.append({"session": "child", "reason": "failed"})
        return target

    monkeypatch.setattr(core, "stop_session", stop)
    runner = CliRunner()
    failed = runner.invoke(cli.app, ["stop", "root"])
    assert failed.exit_code == 3
    assert "child: failed" in failed.output
    assert runner.invoke(cli.app, ["stop", "--no-cascade", "root"]).exit_code == 0
    assert seen == [True, False]


def test_deep_cascade(ctx, monkeypatch):
    records = {}
    for index in range(1201):
        uuid = str(index)
        crew = sessions.Crew(str(index - 1) if index else None, "session", 1, False, "now", "task")
        records[uuid] = sessions.Record("bg", "/", uuid, crew=crew)
    monkeypatch.setattr(sessions, "read", lambda paths: records)
    assert core._cascade_order(ctx, "0", core.StopResult()) == [str(i) for i in range(1200, 0, -1)]
    records["0"] = sessions.Record(
        "bg", "/", "0", crew=sessions.Crew("1200", "session", 1, False, "now", "task")
    )
    assert core._cascade_order(ctx, "0", core.StopResult()) == [str(i) for i in range(1200, 0, -1)]


def test_cascade_serializes_detach_and_spawn(ctx, monkeypatch):
    for uuid, parent in [("root", None), ("child", "root")]:
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    live = [Session("background", u, u, u, "/", 1, None, None, None) for u in ("root", "child")]
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "resolve_session", lambda *args: live[0])
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)
    monkeypatch.setattr(core, "crew_target", lambda ctx, caller, ref: ref)
    entered = threading.Event()
    release = threading.Event()
    detached = threading.Event()
    spawned = threading.Event()

    def stop(ctx, session_id, account, pacing, job=""):
        if session_id == "child":
            entered.set()
            assert release.wait(5)

    def spawn(*args):
        spawned.set()
        msg = "test spawn"
        raise CcError(msg)

    def run_spawn():
        with pytest.raises(CcError, match="test spawn"):
            core.crew_spawn(ctx, identity.Caller(None, "cli", "env"), core.CrewSpawnRequest("task"))

    monkeypatch.setattr(core, "stop_held", stop)
    monkeypatch.setattr(core, "_crew_spawn", spawn)
    cascade = threading.Thread(target=core.stop_session, args=(ctx, "root"))
    detach = threading.Thread(
        target=lambda: (
            core.crew_detach(ctx, identity.Caller(None, "cli", "env"), "child"),
            detached.set(),
        )
    )
    creator = threading.Thread(target=run_spawn)
    cascade.start()
    assert entered.wait(5)
    detach.start()
    creator.start()
    assert not detached.wait(0.2)
    assert not spawned.wait(0.2)
    release.set()
    for thread in (cascade, detach, creator):
        thread.join(5)
        assert not thread.is_alive()
    assert detached.is_set()
    assert spawned.is_set()


def test_cli_reports_child_and_target_failures(ctx, monkeypatch):
    monkeypatch.setattr(core.Context, "load", lambda: ctx)

    def stop(ctx, ref, *, force, result):
        result.stopped.append("good")
        result.failed.append({"session": "bad", "reason": "child failed"})
        msg = "target failed"
        raise CcError(msg)

    monkeypatch.setattr(core, "stop_session", stop)
    result = CliRunner().invoke(cli.app, ["stop", "root"])
    assert result.exit_code == 3
    assert all(
        message in result.output
        for message in ("stopped good", "bad: child failed", "target failed")
    )


def test_mcp_stop_reports_cascade_results(ctx, monkeypatch):
    target = Session("background", "root", "root", "root", "/", 1, None, None, None)
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller(None, "cli", "env"))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [target])
    monkeypatch.setattr(core, "resolve_session", lambda *args: target)
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)
    monkeypatch.setattr(core, "started_by_cc", lambda *args: True)
    monkeypatch.setattr(mcp_server, "_about", lambda *args: {})

    def stop(ctx, ref, *, result, found):
        assert found.session is target  # the session MCP resolved, never looked up again
        result.stopped.append("root")
        result.failed.append({"session": "child", "reason": "failed"})
        result.skipped_independent.append("ind")
        return target

    monkeypatch.setattr(core, "stop_session", stop)
    result = mcp_server.stop_session("root")
    assert result["stopped"] is True
    assert result["stopped_sessions"] == ["root"]
    assert result["failed"] == [{"session": "child", "reason": "failed"}]
    assert result["skipped_independent"] == ["ind"]


def test_refusals_are_audited(ctx, monkeypatch):
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("caller", "session", "env"))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)

    def refuse(*args):
        msg = "not your descendant"
        raise CcError(msg)

    monkeypatch.setattr(core, "crew_target", refuse)
    for tool in (mcp_server.crew_stop, mcp_server.crew_resume, mcp_server.crew_detach):
        with pytest.raises(ToolError, match="descendant"):
            tool("target")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [event["kind"] for event in events] == ["stop-failed", "resume", "detach"]
    assert all(
        event["by"] == "caller" and event["cascade_root"] == "target" and event["reason"]
        for event in events
    )


def test_keepalive_refusal_is_audited(ctx, monkeypatch):
    target = Session("background", "root", "root", "root", "/", 1, None, None, None)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [target])
    monkeypatch.setattr(core, "resolve_session", lambda *args: target)
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: SimpleNamespace(key="pin"))
    with pytest.raises(CcError, match="keepalive"):
        core.stop_session(ctx, "root", result=core.StopResult(by="caller"))
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["kind"] == "stop-skipped"
    assert event["by"] == "caller"
    assert event["cascade_root"] == "root"
    assert event["reason"]


@pytest.mark.parametrize("ref", ["missing", "shared"])
@pytest.mark.parametrize("via_mcp", [False, True])
def test_stop_resolution_failure_is_audited_once(ctx, monkeypatch, ref, via_mcp):
    live = [Session("background", u, u, "shared", "/", 1, None, None, None) for u in ("a", "b")]
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: live)
    monkeypatch.setattr(core, "_stopped_tmux", lambda *args: None)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("caller", "session", "env"))

    def stop():
        return (
            mcp_server.stop_session(ref)
            if via_mcp
            else core.stop_session(ctx, ref, result=core.StopResult(by="caller"))
        )

    with pytest.raises((CcError, ToolError)):
        stop()
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert len(events) == 1
    assert events[0]["kind"] == "stop-failed"
    assert events[0]["session"] == ref
    assert events[0]["by"] == "caller"
    assert events[0]["reason"]


@pytest.mark.parametrize("via_mcp", [False, True])
def test_stop_malformed_bindings_are_audited_once(ctx, monkeypatch, via_mcp):
    target = Session("background", "root", "root", "root", "/", 1, None, None, None)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [target])
    monkeypatch.setattr(core, "resolve_session", lambda *args: target)
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("caller", "session", "env"))
    bindings = keepalive.bindings_file(ctx.paths)
    bindings.parent.mkdir(parents=True, exist_ok=True)
    bindings.write_text("{bad")

    def stop():
        return (
            mcp_server.stop_session("root")
            if via_mcp
            else core.stop_session(ctx, "root", result=core.StopResult(by="caller"))
        )

    with pytest.raises((CcError, ToolError)):
        stop()
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert len(events) == 1
    assert events[0]["kind"] == "stop-failed"
    assert events[0]["session"] == "root"
    assert events[0]["by"] == "caller"
    assert events[0]["reason"]


def test_stop_lock_timeout_is_audited_once(ctx, monkeypatch):
    lock = keepalive.crew_lifecycle_lock
    with lock(ctx.paths):
        monkeypatch.setattr(keepalive, "crew_lifecycle_lock", lambda paths: lock(paths, wait=0))
        with pytest.raises(CcError, match="crew lifecycle is locked"):
            core.stop_session(ctx, "target", result=core.StopResult(by="caller"))
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert len(events) == 1
    assert events[0]["kind"] == "stop-failed"
    assert events[0]["session"] == "target"
    assert events[0]["by"] == "caller"
    assert "locked" in events[0]["reason"]


def test_doctor_stopped_parent_and_independent_exemption(ctx):
    for uuid, parent, independent in [
        ("parent", None, False),
        ("child", "parent", False),
        ("ind", "parent", True),
    ]:
        crew = sessions.Crew(parent, "session", 1, independent, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    live = [Session("background", u, u, u, "/", 1, None, None, None) for u in ("child", "ind")]
    reg = core.registry.Registry(live, {}, {}, [], None)
    lines = core._sessions_lines(ctx, reg)
    assert ("crew orphans: 1", True) in lines
    assert ("crew orphan parents: child (see `ccs crew tree`)", True) in lines


def test_failed_resume_and_detach_are_audited(ctx, monkeypatch):
    def refuse(*args, **kwargs):
        msg = "cannot continue"
        raise CcError(msg)

    monkeypatch.setattr(core.Context, "read", refuse)
    with pytest.raises(CcError, match="cannot continue"):
        core.resume_session(ctx, "target", detach=True, audit_by="caller")
    monkeypatch.setattr(core, "crew_target", lambda *args: "target")
    with pytest.raises(CcError, match="no crew parent"):
        core.crew_detach(ctx, identity.Caller("caller", "session", "env"), "target")
    events = [
        json.loads(line)
        for line in (ctx.paths.state_dir / "crew/events.jsonl").read_text().splitlines()
    ]
    assert [event["kind"] for event in events] == ["resume", "detach"]
    assert all(event["reason"] and event["by"] == "caller" for event in events)


def _lineage(ctx, monkeypatch, parents):
    for uuid, parent in parents.items():
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    monkeypatch.setattr(core.Context, "load", lambda: ctx)
    monkeypatch.setattr(core.Context, "read", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core,
        "resolve_resumable",
        lambda ref, reg, only="": Session("background", ref, ref, ref, "/", 1, None, None, None),
    )


def test_crew_resume_releases_the_crew_lock_before_the_slow_finish(ctx, monkeypatch):
    """#99: the finish step (`_wait_for_rc`, up to ~35 s) runs after the crew lock is released."""
    _lineage(ctx, monkeypatch, {"root": None, "child": "root"})
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("root", "session", "env"))
    monkeypatch.setattr(core, "_resume_held", lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(core, "session_account", lambda *args, **kwargs: None)
    monkeypatch.setattr(core.events, "validate", lambda paths: None)
    entered, release = threading.Event(), threading.Event()

    def slow_finish(*args, **kwargs):  # stands in for `_finish`, which waits in `_wait_for_rc`
        entered.set()
        assert release.wait(10)
        return SimpleNamespace(outcome="already running")

    monkeypatch.setattr(core, "_finish", slow_finish)
    worker = threading.Thread(
        target=lambda: core.crew_resume(
            core.Context.load(), identity.Caller("root", "session", "env"), "child"
        )
    )
    worker.start()
    try:
        assert entered.wait(5)
        with keepalive.crew_lifecycle_lock(ctx.paths, wait=0.5):
            pass
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()


@pytest.mark.parametrize("tool", ["crew_stop", "crew_resume"])
def test_crew_target_is_checked_under_the_lock_that_acts(ctx, monkeypatch, tool):
    """#99: the target leaves the caller's lineage while the tool waits for the lock: refused."""
    _lineage(ctx, monkeypatch, {"root": None, "child": "root"})
    monkeypatch.setattr(identity, "caller", lambda: identity.Caller("root", "session", "env"))
    live = Session("background", "child", "child", "child", "/", 1, None, None, None)
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: [live])
    monkeypatch.setattr(core, "resolve_session", lambda *args: live)
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)
    acted = []
    monkeypatch.setattr(core, "_stop_one", lambda ctx, s, **kwargs: acted.append(s.session_id))
    monkeypatch.setattr(core, "_resume_start", lambda ctx, ref, options: acted.append(ref))
    monkeypatch.setattr(mcp_server, "_started", lambda ctx, result: {})
    original = keepalive.crew_lifecycle_lock
    waiting = threading.Event()
    real_flock = fcntl.flock

    def contended(fd, operation):
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            waiting.set()  # the worker tried the lock and found it held
            raise

    monkeypatch.setattr(keepalive.fcntl, "flock", contended)
    errors: list[ToolError] = []

    def run():
        try:
            getattr(mcp_server, tool)("child")
        except ToolError as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    with original(ctx.paths):
        worker.start()
        assert waiting.wait(5)
        moved = sessions.Crew(None, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, "child", lambda _: sessions.Record("bg", "/", "n", crew=moved))
    worker.join(5)
    assert not worker.is_alive()
    assert acted == []
    assert len(errors) == 1
    assert "descendant" in str(errors[0])


@pytest.mark.parametrize("who", [None, identity.Caller(None, "unknown", "env")])
@pytest.mark.parametrize(
    ("tool", "kind"),
    [("crew_stop", "stop-failed"), ("crew_resume", "resume"), ("crew_detach", "detach")],
)
def test_mutating_crew_tools_refuse_an_unidentified_caller(ctx, monkeypatch, who, tool, kind):
    _lineage(ctx, monkeypatch, {"root": None, "child": "root"})
    monkeypatch.setattr(identity, "caller", lambda: who)
    with pytest.raises(ToolError, match="cannot identify the calling session; refusing"):
        getattr(mcp_server, tool)("child")
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["kind"] == kind
    assert event["by"] == "unknown"
    crew = sessions.read(ctx.paths)["child"].crew
    assert crew is not None
    assert not crew.independent


@pytest.mark.parametrize(
    "who", [identity.Caller(None, "unknown", "env"), identity.Caller(None, "session", "env")]
)
def test_crew_send_refuses_an_unidentified_caller(ctx, monkeypatch, who):
    _lineage(ctx, monkeypatch, {"root": None, "child": "root"})
    monkeypatch.setattr(identity, "caller", lambda ctx=None: who)
    with pytest.raises(ToolError, match="cannot identify the calling session; refusing"):
        mcp_server.crew_send("child", "hello")
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert event["record_kind"] == "failure"
    assert event["from"] == "unknown"
    assert "cannot identify" in event["detail"]


def test_crew_target_refuses_an_unidentified_non_cli_caller(ctx, monkeypatch):
    _lineage(ctx, monkeypatch, {"root": None, "child": "root"})
    assert core.crew_target(ctx, identity.Caller(None, "cli", "env"), "child") == "child"
    with pytest.raises(CcError, match="cannot identify the calling session"):
        core.crew_target(ctx, identity.Caller(None, "unknown", "env"), "child")


def test_caller_label_never_calls_an_mcp_caller_cli():
    assert core.caller_label(identity.Caller("abc", "session", "env")) == "abc"
    assert core.caller_label(identity.Caller(None, "cli", "env")) == "cli"
    assert core.caller_label(identity.Caller(None, "unknown", "env")) == "unknown"
    assert core.caller_label(None) == "unknown"


def _job(job_id, uuid, account="", name="job", pid=1, kind="background"):
    return Session(kind, job_id, uuid, name, "/", pid, None, None, None, account)


def _stale_stop_setup(ctx, monkeypatch, fresh):
    """Root `r` (job `a1`) with a child; the listing the stop reads under the lock is `fresh`."""
    for uuid, parent in [("r", None), ("c", "r")]:
        crew = sessions.Crew(parent, "session", 1, False, "now", "task")
        sessions.update(ctx.paths, uuid, lambda _, c=crew: sessions.Record("bg", "/", "n", crew=c))
    monkeypatch.setattr(core, "read_sessions", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(core, "keepalive_entry", lambda *args: None)
    stopped = []
    monkeypatch.setattr(core, "_stop_one", lambda ctx, s, **kw: stopped.append(s.session_id))
    monkeypatch.setattr(core, "_running_or_starting", lambda ctx: [s for s in fresh if s.live])
    return stopped


CHILD = _job("c1", "c")


@pytest.mark.parametrize(
    "fresh",
    [
        [CHILD],  # the job ended
        [_job("b2", "r"), CHILD],  # its conversation now runs as another job
        [_job("a1", "r", account="other"), CHILD],  # the id is now on another account
        [_job("a1", "r2"), CHILD],  # the id now belongs to another conversation
    ],
    ids=["ended", "replaced", "moved-account", "other-conversation"],
)
def test_a_stop_refuses_a_job_that_changed_since_it_was_chosen(ctx, monkeypatch, fresh):
    stopped = _stale_stop_setup(ctx, monkeypatch, fresh)
    chosen = _job("a1", "r")
    with pytest.raises(CcError, match="not stopping job"):
        core.stop_session(ctx, "r", found=core.Chosen(chosen))
    assert stopped == []  # the child is not stopped either


def test_a_stop_of_the_same_job_goes_ahead_with_the_fresh_row(ctx, monkeypatch):
    stopped = _stale_stop_setup(ctx, monkeypatch, [_job("a1", "r", name="renamed"), CHILD])
    result = core.stop_session(ctx, "r", found=core.Chosen(_job("a1", "r")))
    assert result.name == "renamed"
    assert stopped == ["c", "r"]


def test_a_tmux_row_is_found_again_by_its_conversation_id(ctx, monkeypatch):
    row = _job("", "r", kind="interactive")
    stopped = _stale_stop_setup(ctx, monkeypatch, [row, CHILD])
    core.stop_session(ctx, "r", found=core.Chosen(row))
    assert stopped == ["c", "r"]
    stopped.clear()
    monkeypatch.setattr(core, "read_sessions", lambda *a, **k: [CHILD])
    with pytest.raises(CcError, match="not stopping"):
        core.stop_session(ctx, "r", found=core.Chosen(row))
    assert stopped == []


def test_a_stop_asks_the_callers_own_test_of_the_fresh_row(ctx, monkeypatch):
    stopped = _stale_stop_setup(ctx, monkeypatch, [_job("a1", "r", name="other"), CHILD])
    with pytest.raises(CcError, match="no longer what was chosen"):
        core.stop_session(ctx, "r", found=core.Chosen(_job("a1", "r"), lambda s: s.name == "job"))
    assert stopped == []
