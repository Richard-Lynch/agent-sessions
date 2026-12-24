"""Issue #13 PR 1: `observe`, the `stop`/`start` primitives, the uuid lock, rows keyed by uuid."""

import json
import threading
from pathlib import Path

import pytest

from agent_sessions import core, keepalive, mcp_server, registry, sessions
from agent_sessions.claude import argv, process_tree
from agent_sessions.errors import (
    CcError,
    NotConfirmedError,
    SourceUnreadableError,
    StartUnknownError,
)
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, FAST, ID, SID, record
from tests.test_supervise import configured

pytestmark = pytest.mark.usefixtures("trusted_tmp")

EXTERNAL: dict[str, object] = {
    "kind": "interactive",
    "sessionId": SID,
    "name": "t1",
    "cwd": "/home/user/project",
    "pid": 2001,
    "status": "idle",
}
STOPPED = record("t1", state="stopped", pid=None, status=None)


def stopped_at(cwd: Path) -> dict[str, object]:
    return {**STOPPED, "cwd": str(cwd)}


# --- observe --------------------------------------------------------------------------------------


def test_observe_reads_claude_and_ps_never_the_store(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    sessions.commit(ctx.paths, SID, sessions.Record("bg", "/w", "t1"))
    fake_claude.agents([STOPPED], include_all=True)
    assert core.observe(ctx, SID).where is core.Where.STOPPED
    fake_claude.agents([record("t1")], include_all=True)
    seen = core.observe(ctx, SID)
    assert seen.where is core.Where.BG
    assert seen.running
    assert seen.live is not None
    assert seen.job is not None
    fake_claude.tools.gone(1001)  # claude still says a pid, but no process has it: not live
    assert core.observe(ctx, SID).where is core.Where.STOPPED


def test_observe_external_and_two_writers(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([STOPPED, EXTERNAL], include_all=True)
    seen = core.observe(ctx, SID)
    assert seen.where is core.Where.EXTERNAL
    assert seen.job is not None  # the ended job is still the bare-resume handle
    fake_claude.agents([record("t1"), EXTERNAL], include_all=True)
    seen = core.observe(ctx, SID)
    assert "2 processes run this one conversation" in seen.problem
    with pytest.raises(CcError, match="cc refuses to act on it"):
        seen.refuse_unsure("t1")


def test_observe_cannot_tell_when_a_source_fails(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.set("agents_cmd", rc=1, stderr="daemon gone")
    seen = core.observe(ctx, SID)
    assert seen.where is core.Where.UNKNOWN
    with pytest.raises(SourceUnreadableError, match="cannot tell whether t1 is running"):
        seen.refuse_unsure("t1")
    fake_claude.set("agents_cmd")
    fake_claude.agents([record("t1")], include_all=True)
    fake_claude.tools.remove("ps")
    assert core.observe(ctx, SID).where is core.Where.UNKNOWN


# --- stop -----------------------------------------------------------------------------------------


def test_stop_waits_until_the_process_is_gone_and_claude_lists_none(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("t1")])
    evidence = core.stop_held(ctx, SID, None, FAST)
    assert evidence == f"stopped t1 ({ID}): pid 1001 is gone"
    calls = fake_claude.argvs()
    stop = calls.index(["stop", ID])
    assert ["agents", "--json", "--all"] in calls[stop:]  # it looked again after the stop
    assert core.stop_held(ctx, SID, None, FAST) == "t1 was not running"


def test_verified_stop_marks_only_that_job_and_resume_clears_it(ctx, fake_claude, tmp_path):
    sessions.commit(ctx.paths, SID, sessions.Record("bg", str(tmp_path), "t1"))
    fake_claude.agents([record("t1")])
    core.stop_held(ctx, SID, None, FAST)
    (fake_claude.root / "stopped.json").unlink()
    raw = record("t1", state="blocked", pid=None, status=None, cwd=str(tmp_path))
    assert core.parse_agents(json.dumps([raw]))[0].state is core.State.DEAD
    fake_claude.agents([raw], include_all=True)
    assert core.crew_tree(ctx, SID)[0]["state"] == "stopped"
    fake_claude.agents([{**raw, "id": "bbbbbbbb"}], include_all=True)
    assert core.crew_tree(ctx, SID)[0]["state"] == "dead"
    fake_claude.agents([raw], include_all=True, before_start=True)
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert sessions.read(ctx.paths)[SID].stopped_job == ""


def test_stop_fails_closed_when_it_cannot_verify(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("t1")])
    monkeypatch.setattr(core.process_tree, "wait_gone", lambda *_a, **_k: False)
    with pytest.raises(NotConfirmedError, match="still runs after 30 s: cannot verify"):
        core.stop_held(ctx, SID, None, FAST)


def test_stop_fails_closed_while_claude_still_lists_a_pid(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("t1")])
    live = core.read_sessions(ctx, include_all=True)
    monkeypatch.setattr(core, "read_account_sessions", lambda *_a, **_k: live)
    quick = core.Pacing(poll=0.01, sleep=lambda _: None, stop_wait=0.05)
    with pytest.raises(NotConfirmedError, match="claude still lists a process for t1"):
        core.stop_held(ctx, SID, None, quick)


def test_stop_refuses_a_session_running_outside_cc(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([STOPPED, EXTERNAL], include_all=True)
    with pytest.raises(CcError, match=r"runs outside cc \(pid 2001\).*ccs adopt"):
        core.stop_held(ctx, SID, None, FAST)
    assert not any(a[0] == "stop" for a in fake_claude.argvs())


def test_lifecycle_refuses_a_conflict_record(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    sessions.update(
        ctx.paths,
        SID,
        lambda _: sessions.Record("bg", str(tmp_path), "t1", conflict=("sub1", "sub2")),
    )
    fake_claude.agents([record("t1")])
    with pytest.raises(CcError, match="recorded on sub1, sub2"):
        core.stop_session(ctx, "t1", pacing=FAST)
    with pytest.raises(CcError, match="recorded on sub1, sub2"):
        core.send_message(ctx, "t1", core.SendRequest(text="hi"), FAST)
    with pytest.raises(CcError, match="recorded on sub1, sub2"):
        core.rename_session(ctx, "t1", "new", FAST)
    fake_claude.agents([], include_all=False)
    fake_claude.agents([stopped_at(tmp_path)], include_all=True)
    with pytest.raises(CcError, match="recorded on sub1, sub2"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert not any(a[0] in {"stop", "--bg"} for a in fake_claude.argvs())


# --- start ----------------------------------------------------------------------------------------


def launch(tmp_path: Path, **extra: object) -> core.Launch:
    base: dict[str, object] = {
        "work_dir": tmp_path,
        "name": "t1",
        "args": ("--resume", SID),
        "options": (),
        "pending": None,
        "uuid": SID,
    }
    return core.Launch(**{**base, **extra})  # pyrefly: ignore[bad-argument-type] test shorthand


def test_start_refuses_a_conversation_running_anywhere(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    for listing in ([record("t1")], [STOPPED, EXTERNAL]):
        fake_claude.agents(listing, include_all=True)
        with pytest.raises(CcError, match="already running"):
            core._launch(ctx, launch(tmp_path), [], FAST)
    fake_claude.set("agents_cmd", rc=1)
    with pytest.raises(SourceUnreadableError, match="cannot tell"):
        core._launch(ctx, launch(tmp_path), [], FAST)
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())


def test_a_keepalive_conversation_only_ever_starts_on_bg(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    keepalive.bind(ctx.paths, "k1", core.parse_agents(json.dumps([record("t1")]))[0])
    fake_claude.agents([stopped_at(tmp_path)], include_all=True)
    with pytest.raises(CcError, match="keepalive session 'k1': it runs on bg"):
        core._launch(ctx, launch(tmp_path, backend="tmux"), [], FAST)


def test_a_resume_with_a_job_is_bare_and_keeps_the_recorded_options(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    options = ("--permission-mode", "plan", "--add-dir", "/x")
    sessions.commit(ctx.paths, SID, sessions.Record("bg", str(tmp_path), "t1", argv=options))
    fake_claude.agents([stopped_at(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert result.session.session_id == SID
    assert fake_claude.bg_call()["argv"] == ["--bg", "--resume", SID]
    assert sessions.read(ctx.paths)[SID].argv == options


def test_a_corrupt_store_refuses_lifecycle_but_list_still_shows_claudes_rows(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx.paths.sessions_file.parent.mkdir(parents=True)
    ctx.paths.sessions_file.write_text("{broken")
    fake_claude.agents([record("t1")])
    listing = core.list_sessions(ctx)
    assert [row.session.name for row in listing.rows] == ["t1"]
    assert listing.rows[0].backend == "bg"  # live: observed
    assert listing.sources[core.SESSIONS_SOURCE].startswith("cannot read")
    assert "(sessions.json) cannot read" in core.format_plain(listing)
    with pytest.raises(SourceUnreadableError):
        core.stop_session(ctx, "t1", pacing=FAST)
    fake_claude.agents([])
    fake_claude.agents([stopped_at(tmp_path)], include_all=True)
    stopped = core.list_sessions(ctx, include_all=True, every_age=True)
    assert stopped.rows[0].backend == "?"  # stopped: where it resumes is not known


# --- the lock -------------------------------------------------------------------------------------


def test_send_waits_for_the_conversations_lock(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.agents([record("t1")])
    lock = vars(keepalive.session_lock)["__wrapped__"]  # the function @contextmanager wraps
    monkeypatch.setattr(lock, "__kwdefaults__", {"wait": 0.1})
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with keepalive.session_lock(ctx.paths, SID):
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    try:
        with pytest.raises(CcError, match=f"session {SID} is locked"):
            core.send_message(ctx, "t1", core.SendRequest(text="hi"), FAST)
        with pytest.raises(CcError, match="is locked"):
            core.stop_session(ctx, "t1", pacing=FAST)
    finally:
        release.set()
        holder.join()


# --- adopt, restart -------------------------------------------------------------------------------


def test_adopt_refuses_a_conversation_cc_manages(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    sessions.commit(ctx.paths, SID, sessions.Record("bg", str(tmp_path), "t1"))
    fake_claude.agents([{**EXTERNAL, "cwd": str(tmp_path)}])
    target = core.resolve_adoptable("t1", ctx.read())
    with pytest.raises(CcError, match="is a session cc manages; adopt only takes"):
        core.adopt_session(ctx, target, core.NewRequest(detach=True), pacing=FAST)


def test_restart_fresh_passes_the_recorded_options_as_they_are(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    options = ("--permission-mode", "plan", "--add-dir", "/x")
    sessions.commit(ctx.paths, SID, sessions.Record("bg", str(tmp_path), "t1", argv=options))
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}])
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.restart_session(ctx, "t1", fresh=True, pacing=FAST)
    assert isinstance(result, core.NewResult)
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[-4:] == list(options)
    assert "--worktree" not in bg  # a replacement never makes a worktree


def test_restart_fresh_without_a_record_takes_the_jobs_saved_flags(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    job = ctx.paths.home / ".claude" / "jobs" / ID
    job.mkdir(parents=True)
    flags = ["--remote-control", "--name", "t1", "--debug-file", "/x.log", "--effort", "high"]
    (job / "state.json").write_text(json.dumps({"sessionId": SID, "respawnFlags": flags}))
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}])
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    core.restart_session(ctx, "t1", fresh=True, pacing=FAST)
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[-2:] == ["--effort", "high"]
    assert "/x.log" not in bg


# --- rows keyed by uuid, the listing --------------------------------------------------------------


def test_one_row_per_conversation_with_the_job_id_still_naming_it() -> None:
    ended = core.parse_agents(json.dumps([{**STOPPED, "id": "0f0f0f0f", "startedAt": 1}]))[0]
    live = core.parse_agents(json.dumps([EXTERNAL]))[0]
    other = core.parse_agents(json.dumps([record("x", sessionId="other")]))[0]
    rows, aliases, bg_ids = registry.by_conversation([ended, live, other])
    assert rows == [live, other]
    assert aliases == {("", "0f0f0f0f"): SID}
    assert bg_ids == {SID: "0f0f0f0f", ID: ID}


def test_resolve_prefers_the_live_job_of_a_conversation() -> None:
    old = core.parse_agents(json.dumps([{**STOPPED, "id": "0f0f0f0f", "startedAt": 2}]))[0]
    new = core.parse_agents(json.dumps([record("t1", startedAt=1)]))[0]
    assert core.resolve(SID, [old, new]) is new


def test_list_json_carries_backend_managed_and_the_job_id(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("t1"), EXTERNAL | {"sessionId": "e", "name": "ext"}])
    sessions.commit(ctx.paths, SID, sessions.Record("bg", "/w", "t1"))
    data = core.list_sessions(ctx).as_dict()
    rows = {row["name"]: row for row in data["sessions"]}  # pyrefly: ignore[not-iterable, bad-index] JSON-shaped
    assert rows["t1"]["backend"] == "bg"
    assert rows["t1"]["managed"] is True
    assert rows["t1"]["bg_id"] == ID
    assert rows["t1"]["session_id"] == SID
    assert rows["ext"]["backend"] == core.EXTERNAL
    assert rows["ext"]["managed"] is False
    assert rows["ext"]["bg_id"] is None


# --- doctor ---------------------------------------------------------------------------------------


def test_doctor_reports_the_store(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents([record("t1")])
    sessions.commit(ctx.paths, SID, sessions.Record("bg", "/w", "t1"))
    sessions.commit(ctx.paths, "gone-uuid", sessions.Record("bg", "/w", "gone"))
    sessions.update(
        ctx.paths, "both", lambda _: sessions.Record("bg", "/w", "b", conflict=("a", "b"))
    )
    report = core.doctor(ctx)
    assert "sessions.json: 3 managed conversation(s)" in report.lines
    assert "sessions.json: both was recorded on a, b; refused" in report.problems
    assert "sessions.json: no job or transcript left for gone-uuid" in report.lines
    ctx.paths.sessions_file.write_text("[]")
    assert any(p.startswith("sessions.json: cannot read") for p in core.doctor(ctx).problems)


# --- the pieces underneath ------------------------------------------------------------------------


def test_launch_options_drop_identity_and_lifecycle_flags() -> None:
    flags = (
        "--remote-control",
        "--name",
        "t1",
        "--debug-file",
        "/x",
        "--worktree",
        "w",
        "--resume=u",
        "--dangerously-skip-permissions",
        "--model",
        "opus[1m]",
    )
    assert argv.launch_options(flags) == ("--dangerously-skip-permissions", "--model", "opus[1m]")
    with pytest.raises(CcError, match="--tmux is set by cc itself"):
        argv.check_passthrough(("--tmux",))


def test_new_argv_options_are_what_the_record_keeps(tmp_path: Path) -> None:
    built = argv.NewArgv(
        name="t1",
        permission="plan",
        debug_file=tmp_path / "d",
        model="opus",
        worktree="w",
        prompt="hi",
        extra=("--add-dir", "/x"),
        saved=("--effort", "high"),
    )
    assert built.options() == (
        "--permission-mode",
        "plan",
        "--model",
        "opus",
        "--add-dir",
        "/x",
        "--effort",
        "high",
    )
    assert built.build()[-2:] == ("--", "hi")


def test_process_checks_fail_closed(fake_claude: FakeClaude) -> None:
    fake_claude.tools.lstart(77, "Mon  5 Jan 09:00:00 2026\n")
    assert process_tree.started_at(77) == "Mon  5 Jan 09:00:00 2026"
    assert process_tree.running(77, "Mon  5 Jan 09:00:00 2026")
    assert not process_tree.running(77, "another start")
    fake_claude.tools.gone(77)
    assert process_tree.started_at(77) is None
    assert process_tree.wait_gone(77, None, wait=0.1, sleep=lambda _: None)
    (fake_claude.tools.root / "gone-77").unlink()
    assert not process_tree.wait_gone(77, None, wait=0.05, sleep=lambda _: None)
    fake_claude.tools.remove("ps")
    with pytest.raises(SourceUnreadableError):
        process_tree.running(77)


def test_a_sigkill_that_does_not_take_fails_closed(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    del fake_claude
    monkeypatch.setattr(core, "_still_same", lambda *_a: True)
    monkeypatch.setattr(core.os, "kill", lambda *_a: None)
    monkeypatch.setattr(core.process_tree, "wait_gone", lambda *_a, **_k: False)
    with pytest.raises(NotConfirmedError, match="still runs after SIGKILL"):
        core.stop_process(4242, "t", grace=0.01, sleep=lambda _: None)


def test_a_record_that_appears_late_is_the_session_not_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    fake_claude.agents([stopped_at(tmp_path)], include_all=True, before_start=True)
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}], include_all=True)
    # claude printed an id the listing never shows: the wait ends, and observe finds it live.
    fake_claude.set("bg", stdout="backgrounded · 0c0c0c0c · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert result.session.id == ID
    assert "started slowly: its record appeared after the wait" in result.notes
    (fake_claude.root / "bg.started").unlink()
    fake_claude.agents([stopped_at(tmp_path)], include_all=True)
    with pytest.raises(StartUnknownError, match="still lists the old job"):
        core.resume_session(ctx, "t1", detach=True, pacing=FAST)


def test_mcp_results_name_the_conversation(
    ctx: core.Context, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    del ctx
    session = core.parse_agents(json.dumps([record("t1")]))[0]
    result = core.HealResult(session, "respawn", healed=True, evidence="hb")
    monkeypatch.setattr(core, "heal_session", lambda *_a, **_k: result)
    data = mcp_server.heal_session("t1")
    assert data["session_id"] == SID
    assert data["id"] == ID
    row = data["session"]
    assert isinstance(row, dict)
    assert row["backend"] == "bg"  # pyrefly: ignore[bad-index] a dict in our own output
    del fake_claude


def test_an_ended_jobs_id_names_its_conversation_even_when_it_runs_elsewhere(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ended = {**stopped_at(tmp_path), "id": "0f0f0f0f"}
    fake_claude.agents([EXTERNAL])
    fake_claude.agents([ended, EXTERNAL], include_all=True)
    reg = ctx.read(include_all=True)
    assert core.resolve_resumable("0f0f0f0f", reg).session_id == SID
    with pytest.raises(CcError, match=r"running outside cc \(pid 2001\)"):
        core.resume_session(ctx, "0f0f0f0f", detach=True, pacing=FAST)
    assert not any(a[0] == "--bg" for a in fake_claude.argvs())


def test_restart_fresh_of_a_keepalive_keeps_every_option_but_what_the_entry_sets(
    home: Path, fake_claude: FakeClaude, tmp_path: Path
) -> None:
    ctx = configured(
        home,
        fake_claude,
        f'[[keepalive]]\nkey = "k1"\nname = "t1"\ndir = "{tmp_path}"\npermission = "plan"\n',
    )
    options = ("--dangerously-skip-permissions", "--agent", "old", "--add-dir", "/x")
    sessions.commit(ctx.paths, SID, sessions.Record("bg", str(tmp_path), "t1", argv=options))
    fake_claude.agents([{**record("t1"), "cwd": str(tmp_path)}])
    keepalive.bind(ctx.paths, "k1", core.read_sessions(ctx, include_all=False)[0])
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    core.restart_session(ctx, "t1", fresh=True, pacing=FAST)
    bg = fake_claude.bg_call()["argv"]
    assert isinstance(bg, list)
    assert bg[-4:] == ["--add-dir", "/x", "--permission-mode", "plan"]
    assert "--dangerously-skip-permissions" not in bg
    assert "--agent" not in bg
    assert keepalive.read_bindings(ctx.paths)["k1"].session_id == SID
