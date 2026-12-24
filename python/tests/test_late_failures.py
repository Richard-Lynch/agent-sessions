"""https://github.com/Richard-Lynch/agent-sessions/issues/204: a failure after the start is a note.

Once ccs knows a session started, a step that fails afterwards (reading claude's list, the debug
file or the phone link, recording it, the audit event, the keepalive binding) never turns the
result into a failure: a caller told "failed" starts the same work a second time. A session that
did not start is still an error, and a move run by a session on itself is refused before it stops.
"""

import json
import os
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import Result
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from agent_sessions import cli, core, keepalive, sessions
from agent_sessions.claude.debug_log import Bridge
from agent_sessions.crew import identity
from agent_sessions.errors import (
    CcError,
    ClaudeFailedError,
    SourceUnreadableError,
    StartUnknownError,
)
from tests.conftest import FakeClaude
from tests.test_core_new import CONNECTED, FAST, ID, SID, arm, record, slow_start
from tests.test_keepalive_flags import MISSING, PACE, Setup, keepalive_session
from tests.test_mcp import call, fast
from tests.test_move import live_bg, managed
from tests.test_supervise import supervisor
from tests.test_tmux_backend import PACE as TMUX_PACE
from tests.test_tmux_backend import UUID, agents, pane_pid, start

__all__ = ["agents", "fast", "keepalive_session"]
pytestmark = pytest.mark.usefixtures("trusted_tmp")

NEW = ["new", "-d", "--name", "t1"]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def unreadable(*_args: object, **_kwargs: object) -> object:
    msg = "claude agents --json exited 1: daemon says no"
    raise SourceUnreadableError(msg)


def request(work: Path) -> core.NewRequest:
    return core.NewRequest(dir=str(work), name="t1", detach=True)


# --- item 3: new --------------------------------------------------------------------------------


@pytest.mark.parametrize("failing", ["read_bridge", "phone_link"])
@pytest.mark.parametrize("error", [SourceUnreadableError("cannot read: x"), OSError("disk")])
def test_new_remote_control_that_cannot_be_read_is_a_note(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    error: Exception,
) -> None:
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(core, failing, fail)
    result = core.new_session(ctx, request(work), FAST)
    assert result.outcome == "RC pending"
    assert (result.session.id, result.link) == (ID, None)
    assert f"could not check Remote Control: {error}" in result.notes[-1]
    assert "HAS started, so do not start it again" in result.notes[-1]


def test_new_remote_control_read_that_comes_back_is_connected(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)
    real = core.read_bridge
    calls: list[int] = []

    def flaky(path: Path, since: float = 0.0) -> Bridge | None:
        calls.append(1)
        if len(calls) == 1:
            msg = "cannot read: once"
            raise SourceUnreadableError(msg)
        return real(path, since)

    monkeypatch.setattr(core, "read_bridge", flaky)
    assert core.new_session(ctx, request(work), FAST).outcome == "RC connected"


def test_new_that_cannot_record_the_session_says_it_runs(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "sessions.json is locked"
        raise CcError(msg)

    monkeypatch.setattr(core, "_record_launch", fail)
    result = core.new_session(ctx, request(work), FAST)
    assert result.session.id == ID
    (note,) = [n for n in result.notes if "could not record it" in n]
    assert "sessions.json is locked" in note
    assert f"`claude stop {ID}` stops it" in note


def daemon_down(fake: FakeClaude) -> None:
    """Every `claude agents --json --all` from now on exits 1, as a restarting daemon's does."""
    fake.set("agents_all_cmd", rc=1, stderr="daemon says no")


def around_find(
    monkeypatch: pytest.MonkeyPatch, *, before: Callable[[], None], after: Callable[[], None]
) -> None:
    """Stage the fake just before `_find_started` looks, and again once it has returned."""
    find: Callable[..., core.Session] = core._find_started

    def wrapped(*args: object, **kwargs: object) -> core.Session:
        before()
        found = find(*args, **kwargs)
        after()
        return found

    monkeypatch.setattr(core, "_find_started", wrapped)


def after_find(fake: FakeClaude, monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    """Stage the fake once `_find_started` has returned: the session has started."""
    fake.set("agents_all_cmd")  # a run's staging never leaks into the next
    around_find(monkeypatch, before=lambda: None, after=then)


def test_new_that_cannot_list_after_claude_printed_its_id_is_start_unknown(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    arm(fake_claude)
    daemon_down(fake_claude)  # a real non-zero `claude agents`, from the first look on
    with pytest.raises(StartUnknownError, match=r"^START UNKNOWN: ") as seen:
        core.new_session(ctx, request(work), FAST)
    message = str(seen.value)
    assert f"printed {ID}, but ccs cannot confirm the session started" in message
    assert f"look for {ID} in `ccs ls` before starting it again" in message
    assert "running" not in message  # neither started nor failed is claimed


def test_the_three_outcomes_have_three_exit_codes_and_an_mcp_marker(
    fake_claude: FakeClaude, work: Path, fast: None
) -> None:
    """Started: 0. Definitely not started: 1. Unknown: 2, `START UNKNOWN:` for an agent."""
    del fast
    arm(fake_claude)
    started = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert started.exit_code == 0, started.output
    data = call("new_session", directory=str(work), name="t1", trust=True)
    assert isinstance(data, dict)
    assert data["started"] is True

    fake_claude.set("bg", rc=1, stderr="Workspace not trusted.")
    refused = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert refused.exit_code == 1
    with pytest.raises(ToolError) as failed:
        call("new_session", directory=str(work), name="t1", trust=True)
    assert "START UNKNOWN" not in str(failed.value)

    arm(fake_claude)
    daemon_down(fake_claude)
    unknown = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert unknown.exit_code == 2
    assert "START UNKNOWN: " in unknown.output
    with pytest.raises(ToolError, match=r"START UNKNOWN: ") as marked:
        call("new_session", directory=str(work), name="t1", trust=True)
    assert f"look for {ID} in `ccs ls`" in str(marked.value)

    arm(fake_claude)
    fake_claude.agents([], include_all=True)  # readable, but the session never appears
    never = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert never.exit_code == 2
    assert "START UNKNOWN: " in never.output


def test_a_failed_session_followed_by_an_unreadable_list_is_still_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking for it: the first listing says it failed, every later one cannot be read."""
    arm(fake_claude)
    around_find(
        monkeypatch, before=lambda: stage_failed_then_unreadable(fake_claude), after=lambda: None
    )
    with pytest.raises(CcError, match="failed right after starting") as seen:
        core.new_session(ctx, request(work), FAST)
    assert not isinstance(seen.value, StartUnknownError)


def stage_failed_then_unreadable(fake: FakeClaude) -> None:
    """The wait's first listing says `failed`; every one after it exits 1."""
    calls = fake.root / "agents_all.calls"
    n = int(calls.read_text().strip()) if calls.exists() else 0
    fake.agents([record("t1", state="failed", pid=None, status=None)], include_all=True, call=n + 1)
    fake.set(f"agents_all_cmd.{n + 1}", rc=0)
    daemon_down(fake)
    fake.logs(ID, "Error: no API key\n")


def test_failed_then_unreadable_while_waiting_for_remote_control_is_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_start(fake_claude, None)
    after_find(fake_claude, monkeypatch, lambda: stage_failed_then_unreadable(fake_claude))
    with pytest.raises(CcError, match="failed right after starting"):
        core.new_session(ctx, request(work), FAST)


def test_failed_then_unreadable_is_a_failure_over_the_cli_and_mcp(
    fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch, fast: None
) -> None:
    del fast
    slow_start(fake_claude, None)
    after_find(fake_claude, monkeypatch, lambda: stage_failed_then_unreadable(fake_claude))
    out = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert out.exit_code == 1
    assert "failed right after starting" in out.output
    slow_start(fake_claude, None)
    after_find(fake_claude, monkeypatch, lambda: stage_failed_then_unreadable(fake_claude))
    with pytest.raises(ToolError, match="failed right after starting"):
        call("new_session", directory=str(work), name="t1", trust=True)


def test_a_nonzero_agents_while_waiting_is_a_note_not_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_start(fake_claude, None)
    after_find(fake_claude, monkeypatch, lambda: daemon_down(fake_claude))
    result = core.new_session(ctx, request(work), FAST)
    assert result.outcome == core.STARTING
    assert any("could not check Remote Control: `claude agents" in n for n in result.notes)
    assert any("exited 1: daemon says no" in n for n in result.notes)


def test_the_wait_for_remote_control_stays_within_its_budget(
    ctx: core.Context, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    started_at: list[float] = []
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        time=time.time,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
    )
    monkeypatch.setattr(core, "time", fake_time)

    def slow_failure(*_args: object) -> object:
        started_at.append(clock[0])
        clock[0] += 10.0  # a listing's own timeout
        msg = "`claude agents --json` exited 1: down"
        raise ClaudeFailedError(msg)

    monkeypatch.setattr(core, "_listed_again", slow_failure)
    session = core.parse_agents(json.dumps([record("t1", pid=None, status=None)]))[0]
    launch = core.Launch(work_dir=work, name="t1", args=(), options=(), pending=None)
    held = core.Started(launch, session, work / "x.debug.log", 0.0, ())
    pacing = core.Pacing(rc_wait=30.0, poll=5.0, sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    outcome, _link, notes = core._wait_for_rc(ctx, held, pacing)
    assert outcome == "RC pending"
    assert "could not check Remote Control" in notes[0]
    assert clock[0] <= 30.0 + 10.0
    assert all(at < 30.0 for at in started_at)  # none starts after the deadline


def test_a_session_that_never_started_is_still_a_failure_over_the_cli(
    fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", rc=1, stderr="Workspace not trusted. Run `claude` in it once.")
    result = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert result.exit_code == 1
    assert "error: " in result.output


def test_a_session_that_never_started_is_still_a_failure(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", rc=1, stderr="no")
    with pytest.raises(ClaudeFailedError):
        core.new_session(ctx, request(work), FAST)


def test_a_session_that_ended_as_it_started_is_still_a_failure_after_the_wait(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n")
    fake_claude.agents([record("t1", state="failed", pid=None, status=None)], include_all=True)
    fake_claude.logs(ID, "Error: no API key\n")
    with pytest.raises(CcError, match="failed right after starting"):
        core.new_session(ctx, request(work), FAST)


def test_new_note_over_the_cli_and_mcp_is_a_success_that_says_started(
    ctx: core.Context,
    fake_claude: FakeClaude,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del ctx, fast
    arm(fake_claude)

    def fail(*_args: object, **_kwargs: object) -> object:
        msg = "cannot read: the debug file"
        raise SourceUnreadableError(msg)

    monkeypatch.setattr(core, "read_bridge", fail)
    cli_result = CliRunner().invoke(cli.app, [*NEW, str(work)])
    assert cli_result.exit_code == 0, cli_result.output
    assert "could not check Remote Control: cannot read: the debug file" in cli_result.output
    assert f"RC pending: t1 ({ID})" in cli_result.output

    arm(fake_claude)
    data = call("new_session", directory=str(work), name="t1", trust=True)
    assert isinstance(data, dict)
    assert data["started"] is True
    assert data["outcome"] == "RC pending"
    notes = data["notes"]
    assert isinstance(notes, list)
    assert any("do not start it again" in n for n in notes)


# --- item 3: resume, restart, move --------------------------------------------------------------


def test_resume_whose_audit_event_cannot_be_written_is_a_started_session(
    ctx: core.Context, fake_claude: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = record("t1", state="stopped", pid=None, status=None, cwd=str(tmp_path))
    fake_claude.agents([])
    fake_claude.agents([stopped], include_all=True, before_start=True)
    fake_claude.agents([record("t1", cwd=str(tmp_path))], include_all=True)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "events file is locked"
        raise CcError(msg)

    monkeypatch.setattr(core, "lifecycle_event", fail)
    result = core.resume_session(ctx, "t1", detach=True, pacing=FAST)
    assert result.session.id == ID
    assert any("events file is locked" in n and "do not resume it again" in n for n in result.notes)


def test_restart_fresh_whose_keepalive_binding_fails_is_a_started_session(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)

    def fail(*_args: object, **_kwargs: object) -> None:
        msg = "cannot read: keepalive.json is not JSON"
        raise CcError(msg)

    monkeypatch.setattr(core.keepalive, "bind", fail)
    result = core.restart_session(ctx, "demo", fresh=True, pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert result.session.id == ID
    (note,) = [n for n in result.notes if "could not bind it" in n]
    assert "keepalive.json is not JSON" in note
    assert "Do not restart it again" in note


def test_restart_applying_an_entry_with_a_binding_that_fails_is_a_started_session(
    keepalive_session: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    monkeypatch.setattr(core.keepalive, "bind", lambda *_a, **_k: unreadable())
    result = core.restart_session(ctx, "demo", pacing=PACE)
    assert isinstance(result, core.NewResult)
    assert any("could not save its new job id in keepalive entry 'k'" in n for n in result.notes)


def test_move_whose_phone_link_cannot_be_read_is_a_started_session(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    monkeypatch.setattr(core, "phone_link", unreadable)
    result = core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE)
    assert result.session.session_id == UUID
    assert result.outcome == "RC pending"
    assert "could not check Remote Control" in result.notes[-1]
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_crew_spawn_note_is_carried_with_the_child(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finish of a launch that holds a lifecycle lock is the same `_finish`."""
    arm(fake_claude)
    monkeypatch.setattr(core, "phone_link", unreadable)
    result = core.new_session_held(ctx, replace(request(work), name="t1"), FAST)
    assert result.session.id == ID
    assert "HAS started" in result.notes[-1]


# --- item 4: move from inside the session -------------------------------------------------------


def inside(fake: FakeClaude, pid: int, *, other: int | None = None) -> None:
    """A process table where this ccs descends from the claude `pid`."""
    parent = other if other is not None else pid
    extra = f" {other}     1 claude\n" if other is not None else ""
    fake.tools.ps_table(
        f"    1     0 launchd\n {pid}     1 claude\n{extra} {os.getpid()}  {parent} zsh\n"
    )


def test_a_bg_session_cannot_move_itself(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001)
    with pytest.raises(CcError, match="this ccs runs inside t1"):
        core.move_session(ctx, "t1", "tmux", force=True, pacing=TMUX_PACE)
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_tmux_session_cannot_move_itself(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    start(ctx, agents)
    pid = pane_pid(fake_claude)
    inside(fake_claude, pid)
    with pytest.raises(CcError, match="this ccs runs inside t1"):
        core.move_session(ctx, "t1", "bg", force=True, pacing=TMUX_PACE)
    assert pane_pid(fake_claude) == pid
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_mcp_move_of_the_callers_own_session_is_refused(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001)
    with pytest.raises(ToolError, match="this ccs runs inside t1"):
        call("move_session", session="t1", to="tmux")
    assert not any(a[0] == "stop" for a in fake_claude.argvs())
    assert sessions.read(ctx.paths)[UUID].backend == "bg"


def test_a_session_can_move_a_different_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    inside(fake_claude, 1001, other=2002)  # this ccs runs in 2002, not in t1
    result = core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE)
    assert result.session.session_id == UUID
    assert sessions.read(ctx.paths)[UUID].backend == "tmux"


def test_the_owners_own_terminal_can_move_a_session(
    ctx: core.Context, fake_claude: FakeClaude, agents: Path
) -> None:
    live_bg(fake_claude, agents)
    managed(ctx, agents)
    fake_claude.tools.ps_table(
        f"    1     0 launchd\n 1001     1 claude\n 500     1 Terminal\n {os.getpid()}   500 zsh\n"
    )
    assert core.move_session(ctx, "t1", "tmux", pacing=TMUX_PACE).session.session_id == UUID


# --- a fresh restart whose new binding cannot be saved -------------------------------------------

NEW_ID = "0c0c0c0c"
NEW_SID = "00000000-0000-4000-8000-00000000000c"


def stage_fresh_restart(fake: FakeClaude, tmp_path: Path) -> None:
    """`demo` is `ID` until the first `--bg`; then `NEW_ID`, a new conversation, runs it."""
    old = record("demo", cwd=str(tmp_path))
    new = record("demo", cwd=str(tmp_path), id=NEW_ID, sessionId=NEW_SID, pid=1002)
    fake.agents([old], before_start=True)
    fake.agents([old], include_all=True, before_start=True)
    fake.agents([new])
    fake.agents([new], include_all=True)
    fake.set("bg", stdout=f"backgrounded · {NEW_ID} · demo (idle)\n", debug_lines=CONNECTED)
    fake.logs(NEW_ID, "")
    fake.tools.lstart(1002)


def bg_starts(fake: FakeClaude) -> list[list[str]]:
    return [a for a in fake.argvs() if a[0] == "--bg"]


def stops(fake: FakeClaude) -> list[list[str]]:
    return [a for a in fake.argvs() if a[0] == "stop"]


def test_a_fresh_restart_is_refused_before_the_stop_when_the_bindings_look_unwritable(
    keepalive_session: Setup,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = keepalive_session(MISSING)
    stage_fresh_restart(fake_claude, tmp_path)
    before = keepalive.bindings_file(ctx.paths).read_bytes()
    real = os.access
    monkeypatch.setattr(
        keepalive.os,
        "access",
        lambda path, mode: (
            False if Path(path) == keepalive.bindings_file(ctx.paths).parent else real(path, mode)
        ),
    )
    with pytest.raises(CcError, match=r"cannot write: .*keepalive\.json"):
        core.restart_session(ctx, "demo", fresh=True, pacing=PACE)
    assert stops(fake_claude) == []
    assert bg_starts(fake_claude) == []
    assert keepalive.bindings_file(ctx.paths).read_bytes() == before  # the check changes nothing


def test_a_fresh_restart_that_cannot_save_its_binding_says_what_to_do(
    keepalive_session: Setup,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = keepalive_session(MISSING)
    stage_fresh_restart(fake_claude, tmp_path)
    with monkeypatch.context() as broken:
        broken.setattr(core.keepalive, "bind", unreadable)
        broken.setattr(core.keepalive, "write_bindings", unreadable)
        result = core.restart_session(ctx, "demo", fresh=True, pacing=PACE)
        assert isinstance(result, core.NewResult)
        assert result.session.id == NEW_ID
        (note,) = [n for n in result.notes if "could not bind it" in n]
        assert "still points at the old, stopped conversation" in note
        assert "may start a second session or stop this one" in note
        assert "`ccs keep k off`" in note
        # The command it names works in that state: the pause is a flag, not a binding.
        assert not core.keep(ctx, "k", on=False).supervised
    assert keepalive.is_paused(ctx.paths, "k")
    assert keepalive.read_bindings(ctx.paths)["k"].id == ID  # as on main: not touched
    for _ in range(2):  # paused: the supervisor does nothing
        assert supervisor(ctx).tick()["k"][0] == "wait"
    assert len(bg_starts(fake_claude)) == 1


def test_a_supervisor_logs_the_notes_of_the_start_it_made(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = keepalive_session(MISSING)
    entry = ctx.config.keepalive[0]

    def noted(*_args: object, **_kwargs: object) -> core.NewResult:
        session = core.read_sessions(ctx, include_all=False)[0]
        return core.NewResult(
            session, Path(session.cwd), Path("/x"), "RC pending", None, ("a note to read",), None
        )

    monkeypatch.setattr(core, "new_session_held", noted)
    line = supervisor(ctx)._fresh(entry, None)
    assert line.endswith("a note to read")


# --- recording, the debug file, a flag that was not applied --------------------------------------


def test_a_recording_note_never_promises_the_supervisor_leaves_the_session_alone(
    keepalive_session: Setup,
) -> None:
    ctx = keepalive_session(MISSING)
    sessions.update(ctx.paths, SID, lambda _: sessions.Record(backend="bg", dir="/w", name="demo"))
    session = core.read_sessions(ctx, include_all=False)[0]
    kept = core._not_recorded(ctx, session, CcError("locked"))
    assert "the record and keepalive binding it already had stand" in kept
    sessions.update(ctx.paths, SID, lambda _: None)  # no record, but the binding still names it
    note = core._not_recorded(ctx, session, CcError("locked"))
    assert "leave it alone" not in note
    assert "cc has no record of it" in note
    assert "a keepalive binding that names it still lets `ccs supervise` act on it" in note


def test_a_debug_file_whose_link_could_not_be_made_is_reported_where_it_is(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)

    def no_link(self: Path, *_args: object, **_kwargs: object) -> None:
        msg = "symlinks are not supported"
        raise OSError(msg)

    monkeypatch.setattr(Path, "symlink_to", no_link)  # after the rename has happened
    result = core.new_session(ctx, request(work), FAST)
    final = ctx.paths.debug_log(SID)
    assert result.debug_log == final
    assert final.is_file()
    assert any(f"it is at {final}" in n for n in result.notes)
    assert result.outcome == "RC connected"  # read from the file that exists


def test_a_debug_file_that_could_not_be_renamed_is_reported_where_it_is(
    ctx: core.Context, fake_claude: FakeClaude, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(fake_claude)

    def no_rename(self: Path, *_args: object, **_kwargs: object) -> Path:
        msg = "cross-device"
        raise OSError(msg)

    monkeypatch.setattr(Path, "rename", no_rename)
    result = core.new_session(ctx, request(work), FAST)
    assert result.debug_log.name.startswith("pending-")
    assert result.debug_log.is_file()
    assert any(f"it is at {result.debug_log}" in n for n in result.notes)


def test_a_flag_that_was_not_applied_says_the_session_runs(
    keepalive_session: Setup, fake_claude: FakeClaude
) -> None:
    ctx = keepalive_session(MISSING)
    fake_claude.set("rm", rc=1, stderr="no")
    with pytest.raises(CcError, match="with its old flags") as seen:
        core.restart_session(ctx, "demo", pacing=PACE)
    assert "It is running as" in str(seen.value)
    assert "do not start it again" in str(seen.value)
    assert "`ccs restart demo` tries again" in str(seen.value)


# --- crew spawn, through the crew path -----------------------------------------------------------


def test_a_crew_spawn_whose_phone_link_cannot_be_read_is_a_started_child(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del fast
    arm(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    monkeypatch.setattr(core, "phone_link", unreadable)
    original = core.new_session_held
    monkeypatch.setattr(
        core,
        "new_session_held",
        lambda ctx, req, **kw: original(ctx, req, FAST, **kw),
    )
    result = core.crew_spawn(
        ctx,
        identity.Caller(None, "cli", "env"),
        core.CrewSpawnRequest(
            "do work", name="t1", workspace="dir", directory=str(tmp_path), permission="plan"
        ),
    )
    assert result.started.session.id == ID
    assert any("HAS started" in n for n in result.started.notes)
    event = json.loads((ctx.paths.state_dir / "crew/events.jsonl").read_text())
    assert (event["child"], event["ok"]) == (SID, True)
    assert Path(str(result.crew["brief_path"])).is_file()
    assert "partial_success" not in result.crew


# --- an unknown start keeps its type, exit 2 and marker through every caller ---------------------


def transcript_only(ctx: core.Context, fake: FakeClaude, tmp_path: Path) -> None:
    """A conversation with a transcript and no job: `resume` starts it with `--bg`."""
    path = ctx.paths.projects_dir / "p" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True)
    row = {"type": "user", "cwd": str(tmp_path), "message": {"content": "hi"}}
    path.write_text(json.dumps(row) + "\n")
    fake.agents([])
    fake.agents([], include_all=True)
    fake.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake.logs(ID, "")


def assert_unknown_cli(result: Result) -> None:
    assert result.exit_code == 2, result.output
    assert "error: START UNKNOWN: " in result.output


def assert_unknown_mcp(tool: str, **arguments: object) -> str:
    with pytest.raises(ToolError, match=r"START UNKNOWN: ") as seen:
        call(tool, **arguments)
    return str(seen.value)


@pytest.mark.parametrize("how", ["list gone", "record fails"])
def test_resume_keeps_an_unknown_start_through_a_failed_record_or_last_look(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
    how: str,
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    if how == "list gone":  # claude agents fails: the last look cannot tell either
        around_find(monkeypatch, before=lambda: daemon_down(fake_claude), after=lambda: None)
    else:  # the listing is readable and empty, and the record cannot be written

        def fail(*_a: object, **_k: object) -> None:
            msg = "sessions.json is locked"
            raise CcError(msg)

        monkeypatch.setattr(core, "_record_launch", fail)
    out = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert_unknown_cli(out)
    fake_claude.set("agents_all_cmd")  # the CLI's staging is not the tool's
    message = assert_unknown_mcp("resume_session", session=SID, trust=True)
    if how == "record fails":
        assert f"printed {ID}" in message
        assert "sessions.json is locked" in message  # added, never replacing it


def test_applying_keepalive_flags_keeps_an_unknown_start(
    keepalive_session: Setup, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, fast: None
) -> None:
    del fast
    keepalive_session(MISSING)
    around_find(monkeypatch, before=lambda: daemon_down(fake_claude), after=lambda: None)
    original = core.restart_session
    monkeypatch.setattr(core, "restart_session", lambda c, r, **k: original(c, r, pacing=PACE, **k))
    out = CliRunner().invoke(cli.app, ["restart", "demo"])
    assert_unknown_cli(out)
    assert "restarting demo with its entry's flags failed" in out.output  # the second message too


def test_a_fresh_restart_keeps_an_unknown_start(
    keepalive_session: Setup,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del fast
    keepalive_session(MISSING)
    stage_fresh_restart(fake_claude, tmp_path)
    original = core.new_session_held
    monkeypatch.setattr(
        core, "new_session_held", lambda c, r, p=FAST, **k: original(c, r, FAST, **k)
    )
    around_find(monkeypatch, before=lambda: daemon_down(fake_claude), after=lambda: None)
    assert_unknown_cli(CliRunner().invoke(cli.app, ["restart", "demo", "--fresh"]))


@pytest.mark.parametrize("via", ["cli", "mcp"])
def test_a_move_keeps_an_unknown_start(
    ctx: core.Context,
    fake_claude: FakeClaude,
    agents: Path,
    monkeypatch: pytest.MonkeyPatch,
    via: str,
) -> None:
    start(ctx, agents)
    fake_claude.agents([], include_all=True, before_start=True)
    fake_claude.agents([record("t1", sessionId=UUID, cwd=str(agents))], include_all=True)
    fake_claude.tools.lstart(1001)
    fake_claude.set("bg", stdout=f"backgrounded · {ID} · t1 (idle)\n", debug_lines=CONNECTED)
    fake_claude.logs(ID, "")
    original = core.move_session
    quick = replace(TMUX_PACE, find_wait=0.3, poll=0.01, sleep=lambda _: None)
    monkeypatch.setattr(
        core, "move_session", lambda c, r, to, **k: original(c, r, to, pacing=quick)
    )
    around_find(monkeypatch, before=lambda: daemon_down(fake_claude), after=lambda: None)
    if via == "cli":
        assert_unknown_cli(CliRunner().invoke(cli.app, ["bg", "t1"]))
    else:
        assert_unknown_mcp("move_session", session="t1", to="bg")


def test_a_crew_spawn_keeps_an_unknown_start_when_its_audit_cannot_be_written(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arm(fake_claude)
    daemon_down(fake_claude)
    monkeypatch.setattr(core, "ensure_trusted", lambda *args, **kwargs: None)
    original = core.new_session_held
    monkeypatch.setattr(core, "new_session_held", lambda c, r, **k: original(c, r, FAST, **k))

    def no_audit(*_a: object, **_k: object) -> None:
        msg = "events.jsonl is locked"
        raise CcError(msg)

    monkeypatch.setattr(core.events, "append", no_audit)
    out = CliRunner().invoke(
        cli.app,
        ["crew", "spawn", "do work", "--name", "t1", "--workspace", "dir", "--dir", str(tmp_path)],
    )
    assert_unknown_cli(out)
    assert "events.jsonl is locked" in out.output
    del ctx


# --- a retry never turns unknown into started ----------------------------------------------------


def test_a_retry_of_an_unconfirmed_resume_is_unknown_again_and_starts_nothing(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    first = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert_unknown_cli(first)
    record_ = sessions.read(ctx.paths)[SID]
    assert record_.unconfirmed == record_.starting_since != ""
    assert len(bg_starts(fake_claude)) == 1

    retry = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert_unknown_cli(retry)
    assert "Not starting a second one" in retry.output
    assert "started" not in retry.output.replace("START UNKNOWN", "").replace("start", "")
    message = assert_unknown_mcp("resume_session", session=SID, trust=True)
    assert "check `ccs ls`" in message
    assert len(bg_starts(fake_claude)) == 1  # no second session inside the grace

    monkeypatch.setattr(core, "START_GRACE", 0.0)  # the grace is over: it starts again
    after = CliRunner().invoke(cli.app, ["resume", "-d", SID])
    assert len(bg_starts(fake_claude)) == 2, after.output


def test_a_listed_job_is_not_unconfirmed(
    ctx: core.Context, fake_claude: FakeClaude, work: Path
) -> None:
    slow_start(fake_claude, None)  # claude lists it, with no process yet
    result = core.new_session(ctx, request(work), FAST)
    assert result.outcome == core.STARTING
    assert sessions.read(ctx.paths)[SID].unconfirmed == ""


def test_the_unconfirmed_key_is_additive_for_older_readers(
    ctx: core.Context, tmp_path: Path
) -> None:
    sessions.commit(
        ctx.paths,
        SID,
        sessions.Record(
            "bg",
            str(tmp_path),
            "t1",
            starting_since="2026-01-01T00:00:00+00:00",
            unconfirmed="2026-01-01T00:00:00+00:00",
        ),
    )
    stored = json.loads(ctx.paths.sessions_file.read_text())[SID]
    assert stored["starting_since"] == stored["unconfirmed"]  # an older ccs reads the former only
    assert {"backend", "dir", "name", "argv", "since"} <= set(stored)


# --- a failed rename with an older log in place --------------------------------------------------


def test_a_failed_rename_uses_the_pending_file_when_an_old_log_exists(
    ctx: core.Context,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fast: None,
) -> None:
    del fast
    transcript_only(ctx, fake_claude, tmp_path)
    fake_claude.agents([], include_all=True, before_start=True)
    fake_claude.agents([record("t1", sessionId=SID, cwd=str(tmp_path))], include_all=True)
    old = ctx.paths.debug_log(SID)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("an earlier run\n")

    def no_rename(self: Path, *_args: object, **_kwargs: object) -> Path:
        msg = "cross-device"
        raise OSError(msg)

    monkeypatch.setattr(Path, "rename", no_rename)
    result = core.resume_session(ctx, SID, detach=True, pacing=FAST)
    assert result.debug_log.name.startswith("pending-")  # what claude writes, not the old log
    assert any(f"it is at {result.debug_log}" in n for n in result.notes)
    assert old.read_text() == "an earlier run\n"
